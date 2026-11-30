"""Resolve missing model images against local files and entitled Fab attachments."""
from collections import OrderedDict
from pathlib import Path
import re
import uuid

from . import catalog, scene


def package_rank(record, channels):
    """Rank Blender-compatible files. Unlabelled additional files require an explicit choice."""
    name = record["name"]
    words = set(re.findall(r"[a-z0-9]+", Path(name).stem.casefold()))
    if words & {"unreal", "ue", "ue4", "ue5", "unity", "usd", "usdz", "sourceproject"}:
        return None
    channel = catalog.parse_texture(name)["role"]
    if channel and channel not in catalog.enabled_texture_roles(channels, "bump" if "Height" in channels else "off"):
        return None
    if words & {"pbr", "blender", "metalrough", "metalroughness"}:
        return 0
    if channel or words & {"textures", "texture", "maps"} or record.get("format") in {"texture-set", "textures"}:
        return 1
    return 2


def preferred(records, channels):
    ranked = [(package_rank(r, channels), r) for r in records]
    ranks = [rank for rank, _ in ranked if rank is not None]
    return [r for rank, r in ranked if rank == min(ranks)] if ranks else []


def channel_name(name):
    role = catalog.parse_texture(name)["role"]
    return "Height" if role == "Displacement" else role


def included_channels(plan):
    names = [*plan["files"], *plan.get("originalFiles", ())]
    for pack in plan.get("attachments", ()):
        names.extend(pack["files"])
    roles = {channel_name(n) for n in names if Path(n).suffix.lower() in catalog.IMAGES}
    if "ORM" in roles:
        roles.update(("AO", "Roughness", "Metallic"))
    return roles


class ModelCompanions:
    def __init__(self, gallery):
        self.gallery = gallery
        self.pending = OrderedDict()

    def prompt(self, plan, q, message, choices, *, account=None, attachment=None):
        g = self.gallery
        prompt = dict(model=plan, directory=q.get("project_directory", g.project_directory),
                      independent=bool(q.get("independent")), textureK=q.get("textureK") or (q.get("selection") or {}).get("textureK") or 2,
                      origin=g.submission_target(q), account=account or g.library_account, attachment=attachment,
                      choices=choices, remaining=q.get("materialRemaining", []), checked=q.get("materialChecked", False),
                      message=message, token=uuid.uuid4().hex)
        options = [dict(id=key, label=row["label"]) for key, row in choices.items()]
        options.extend([dict(id="localFile", label="选择本地贴图包"), dict(id="retry", label="重新核对贴图"),
                        dict(id="geometry", label="仅导入几何体")])
        result = dict(state="textures", texturePrompt=True, token=prompt["token"], message=message, options=options)
        with g.lock:
            job = g.dispatching_job()
            if job:
                if job["state"] != "下载中" or not g.job_account_current(job):
                    raise ValueError("账号或任务状态已变更，请重新提交")
                prompt["account"] = job["account"]
                result["job"] = job["id"]
                job.update(state="待选择", materialPrompt=prompt, confirmations=[result], notice=message, error="")
            else:
                if len(self.pending) >= 32:
                    self.pending.popitem(last=False)
                self.pending[prompt["token"]] = prompt
        return result

    def local_attachments(self, record):
        from .gallery import cached_format

        g = self.gallery
        with g.lock:
            rows = tuple(g.local_by_asset.get(record.get("uid") or record["hash"], {}).values())
        return [r for r in rows if r["hash"] != record["hash"] and cached_format(r) in {"贴图", "附件"}
                and catalog.package_valid(g.cache, r["hash"], r.get("bytes"))]

    def attach(self, model, plan, q, attachment, *, chosen_files=None, bindings=None, account=None):
        g = self.gallery
        recipe = plan.get("recipe") or g.effective_recipe(q, model.get("kind", "3d-model"))
        names = catalog.local_files(g.cache, attachment)
        images = [n for n in names if Path(n).suffix.lower() in catalog.IMAGES]
        if chosen_files is not None:
            if not set(chosen_files) <= set(images):
                raise ValueError("所选附件成员不存在")
            images = list(chosen_files)
        k = q.get("textureK") or (q.get("selection") or {}).get("textureK") or 2
        meta = dict(hash=attachment["hash"], files=images, bindings=bindings or {})
        try:
            selected = catalog.default_files(images, k, scene.role, dimensions=g.texture_dimensions(attachment),
                channels=recipe["channels"], height_mode=recipe["heightMode"], model_attachment=True)
        except catalog.AmbiguousTextureSelection as err:
            choices = {str(i): dict(label=n, keep=[m for m in images if m not in err.candidates or m == n])
                       for i, n in enumerate(err.candidates)}
            return self.prompt(plan, q, str(err), choices, attachment=meta, account=account)
        if not selected:
            return self.prompt(plan, q, "附件没有本次启用的贴图通道", {}, account=account)
        sets = {}
        for member in selected:
            sets.setdefault(catalog.parse_texture(member)["set_key"], []).append(member)
        member = next(n for n in plan["files"] if Path(n).suffix.lower() in catalog.MODELS)
        affected = {}
        _, missing, slots = catalog.model_image_files(g.cache/"packages"/model["hash"], member, catalog.local_files(g.cache, model),
                                                     missing_slots=affected)
        if missing and not affected:
            affected = {slot: set(missing) for slot in slots}
        other_packs = [a for a in plan.get("attachments", ()) if a["hash"] != attachment["hash"]]
        covered = {slot for a in other_packs for slot in a.get("slotFiles", {})}
        available_names = {Path(n).name.casefold() for n in selected}
        slot_files, unresolved = {}, {}
        for slot in slots:
            matches = catalog.texture_sets_for_slot(slot, sets)
            refs = affected.get(slot, set())
            named_sets = [key for key, names in sets.items() if refs.intersection(Path(n).name.casefold() for n in names)]
            matches = named_sets or matches
            if slot in (bindings or {}):
                anchor = bindings[slot]
                slot_files[slot] = next(names for names in sets.values() if anchor in names) if anchor is not None else []
                continue
            if not matches and len(slots) == 1:
                matches = list(sets)
            if len(matches) == 1:
                slot_files[slot] = sets[matches[0]]
            elif matches:
                unresolved[slot] = matches
            elif slot not in covered and refs - available_names and not q.get("materialRemaining"):
                unresolved[slot] = list(sets)
        source = g.import_source(attachment, k)
        packs = other_packs
        packs.append(dict(hash=attachment["hash"], name=attachment["name"], files=selected, source=source, slotFiles=slot_files))
        request = dict(plan, source=dict(plan["source"], attachments=[dict(hash=a["hash"], members=a["files"]) for a in packs]),
                       attachments=packs)
        if unresolved:
            slot, matches = next(iter(unresolved.items()))
            options = {str(i): dict(label=sets[key][0], slot=slot, member=sets[key][0]) for i,key in enumerate(matches)}
            options["keepSlot"] = dict(label="保留此槽的原材质", slot=slot, member=None)
            return self.prompt(request, q, "请选择材质槽的贴图 · " + slot, options, attachment=meta, account=account)
        return self.next_file(model, request, q, account)

    def next_file(self, model, plan, q, account):
        g = self.gallery
        present = included_channels(plan)
        remaining = [f for f in q.get("materialRemaining", ()) if not channel_name(f["name"]) or channel_name(f["name"]) not in present]
        if remaining:
            channels = (plan.get("recipe") or g.effective_recipe(q, model.get("kind", "3d-model")))["channels"]
            result = self.choose_packages(model, plan, q, remaining, channels, account)
            if result:
                return result
        if not q.get("materialChecked"):
            result = self.prepare(model, plan, dict(q, optionalOnly=True, materialChecked=True))
            if result:
                return result
        g.emit_import(plan, dict(q, materialAccount=account))
        return dict(state="cached", message=g.import_notice())

    def take(self, model, plan, q, file, account):
        if file.get("hash"):
            record = self.gallery.selected_copy(dict(uid=model.get("uid") or file["hash"], hash=file["hash"]))
            return self.attach(model, plan, q, record, account=account)
        return self.queue(model, plan, q, file, account)

    def choose_packages(self, model, plan, q, files, channels, account, *, optional_only=False):
        """A base pack and disjoint single-channel files are complementary. Two skins are alternatives."""
        present = included_channels(plan)
        need = set(channels) - present
        if optional_only:
            need &= {"AO", "Specular", "Height"}
        separate = {}
        for file in files:
            channel = channel_name(file["name"])
            if channel in need and package_rank(file, channels) is not None:
                separate.setdefault(channel, []).append(file)
        bundles = [] if optional_only else preferred([f for f in files if channel_name(f["name"]) is None], channels)
        groups = ([bundles] if bundles else []) + list(separate.values())
        if not groups:
            return None
        # Resolve choices before starting more transfers, retaining other slots/channels.
        multiple = next((group for group in groups if len(group) > 1 or package_rank(group[0], channels) == 2), None)
        if multiple:
            others = [f for group in groups if group is not multiple for f in group]
            choices = {str(i): dict(label=f["name"], package=f) for i, f in enumerate(multiple)}
            return self.prompt(plan, dict(q, materialRemaining=others), "请选择模型使用的贴图包", choices, account=account)
        first, *rest = [group[0] for group in groups]
        return self.take(model, plan, dict(q, materialRemaining=rest), first, account)

    def queue(self, model, plan, q, file, account):
        g = self.gallery
        context = dict(model=plan, textureK=q.get("textureK") or (q.get("selection") or {}).get("textureK") or 2,
                       project_directory=q.get("project_directory", g.project_directory),
                       independent=bool(q.get("independent")), materialRemaining=q.get("materialRemaining", []),
                       materialChecked=q.get("materialChecked", False), **{"import": True})
        listing = dict(uid=model["uid"], title=model.get("title") or model["name"], kind="3d-model")
        result = g.enqueue(dict(uid=model["uid"], file=file["uid"], k=file["k"]),
                           dict(asset=listing, files=[file], account=account), companion=context)
        if isinstance(result, dict):
            return result
        return dict(state="queued", file=file["uid"], message="正在补贴图 · " + file["name"])

    def prepare(self, model, plan, q):
        from .gallery import supported_files

        g = self.gallery
        if plan["mode"] != 0 or q.get("geometryOnly"):
            return None
        recipe = plan.get("recipe") or g.effective_recipe(q, model.get("kind", "3d-model"))
        if not recipe["channels"]:
            return None
        if not q.get("optionalOnly") and (attachments := plan.get("attachments")):
            first = attachments[0]
            local = next((r for r in self.local_attachments(model) if r["hash"] == first["hash"]), None)
            if local and len(attachments) == 1:
                return self.attach(model, plan, q, local, chosen_files=first["files"])
            return None
        member = next(n for n in plan["files"] if Path(n).suffix.lower() in catalog.MODELS)
        _, missing, _ = catalog.model_image_files(g.cache/"packages"/model["hash"], member, catalog.local_files(g.cache, model))
        primary = included_channels(plan) - {None}
        optional_only = q.get("optionalOnly") or not missing
        if optional_only and (not primary or member.lower().endswith(".glb") or
                              not ((set(recipe["channels"]) - primary) & {"AO", "Specular", "Height"})):
            return None
        cached = self.local_attachments(model)
        applicable = [r for r in cached if package_rank(r, recipe["channels"]) is not None]
        desired = (set(recipe["channels"]) - primary) & {"AO", "Specular", "Height"}
        complete_local = (desired <= {channel_name(r["name"]) for r in applicable} if optional_only else
                          any(channel_name(r["name"]) is None for r in applicable))
        if complete_local:
            result = self.choose_packages(model, plan, q, applicable, recipe["channels"], None, optional_only=optional_only)
            if result:
                return result
        if not model.get("uid"):
            return None if optional_only else self.prompt(plan, q, "模型引用的贴图未随文件提供", {})
        submitted_account = g.expected_material_account()
        try:
            access = g.api(dict(op="listingAccess", uid=model["uid"]))
        except (ValueError, OSError):
            if applicable:
                result = self.choose_packages(model, plan, dict(q, materialChecked=True), applicable, recipe["channels"], None,
                                              optional_only=optional_only)
                if result:
                    return result
            if optional_only:
                plan["actualSpecNotice"] = "额外贴图未能联网核对"
                return None
            return self.prompt(plan, q, "无法核对 Fab 贴图，可以重试或选择本地贴图包", {}, account=submitted_account)
        account = access.get("account")
        if (submitted_account and account != submitted_account) or (account and not g.job_account_current(dict(account=account))):
            raise ValueError("Fab 账号已变更，请从当前账号重新提交")
        if access.get("status") != "owned" or not account or (access.get("listing") or {}).get("uid") != model["uid"]:
            if optional_only:
                return None
            return self.prompt(plan, q, "Fab 尚未确认此账号拥有贴图，可以重试或选择本地贴图包", {}, account=account)
        files = [f for f in supported_files(access["files"]) if f["fmt"] in {"贴图", "附件"}]
        cached_ids = {fid for r in applicable for fid in [r.get("file"), *r.get("fileIds", ())] if fid}
        files = [*applicable, *(f for f in files if f["uid"] not in cached_ids)]
        result = self.choose_packages(model, plan, dict(q, materialChecked=True), files, recipe["channels"], account, optional_only=optional_only)
        if result or optional_only:
            return result
        return self.prompt(plan, q, "Fab 没有提供可自动匹配的贴图包", {}, account=account)

    def complete_choice(self, prompt, choice, path):
        g = self.gallery
        plan = prompt["model"]
        model = g.selected_copy(dict(uid=plan["source"].get("uid") or plan["hash"], hash=plan["hash"]))
        q = dict(project_directory=prompt["directory"], independent=prompt["independent"], textureK=prompt["textureK"],
                 materialRemaining=prompt.get("remaining", []), materialChecked=prompt.get("checked", False))
        if choice == "retry":
            result = self.prepare(model, plan, q)
            if result:
                return result
        elif choice == "localFile":
            if not path:
                raise ValueError("请选择本地贴图包")
            from_path = Path(path)
            if not from_path.is_absolute() or from_path.suffix.lower() not in catalog.IMAGES | {".zip"}:
                raise ValueError("请选择贴图或 ZIP 文件")
            names = catalog.package_members(from_path, from_path.name)
            if catalog.package_format(names) != "贴图":
                raise ValueError("所选文件不是贴图包")
            local = catalog.add_package(g.cache, from_path)
            if model.get("uid"):
                local = dict(local, uid=model["uid"], title=model.get("title", ""), format="additional-files")
                catalog.save_package_record(g.cache, local)
            g.record_local(local)
            return self.attach(model, plan, q, local, account=prompt["account"])
        elif choice != "geometry":
            option = prompt["choices"].get(choice)
            if option is None:
                raise ValueError("贴图选项已变更，请重新选择")
            if "package" in option:
                return self.take(model, plan, q, option["package"], prompt["account"])
            meta = prompt.get("attachment") or {}
            digest = option.get("local") or meta.get("hash")
            record = g.selected_copy(dict(uid=model.get("uid") or digest, hash=digest))
            bindings = dict(meta.get("bindings") or {})
            if "slot" in option:
                bindings[option["slot"]] = option["member"]
            return self.attach(model, plan, q, record, chosen_files=option.get("keep", meta.get("files")),
                               bindings=bindings, account=prompt["account"])
        else:
            plan = {k: v for k, v in plan.items() if k not in {"attachments", "originalFiles"}}
            plan["files"] = [n for n in plan["files"] if Path(n).suffix.lower() in catalog.MODELS]
            plan["source"] = {k: v for k, v in plan["source"].items() if k != "attachments"}
            plan["source"]["members"] = list(plan["files"])
        g.emit_import(plan, dict(q, materialAccount=prompt["account"]))
        return dict(state="cached", message=g.import_notice())
