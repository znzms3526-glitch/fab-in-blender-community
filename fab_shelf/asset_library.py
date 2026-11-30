"""Publish downloaded Fab assets as self-contained Blender asset files."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid


class Builder:
    def __init__(self, cache, stop):
        import bpy
        self.cache = cache
        self.root = cache / "blender-assets" / str(bpy.app.version[0])
        self.binary = bpy.app.binary_path
        self.stop = stop

    @staticmethod
    def valid_file(path, marker):
        from .storage import file_matches

        try:
            info = json.loads(marker.read_text(encoding="utf8"))
            digest, size = info["sha256"], info["size"]
            return (isinstance(digest,str) and len(digest)==64 and isinstance(size,int)
                    and size>0 and file_matches(path,size,digest))
        except (OSError,ValueError,KeyError,TypeError):
            return False

    def publish(self, request):
        from .catalog import atomic_json
        from .desktop import lock_file
        from .project_assets import signature

        key = signature(request)
        destination = self.root / (key + ".blend")
        marker = destination.with_suffix(".integrity.json")
        locks = self.root.parent / "locks" / self.root.name
        locks.mkdir(parents=True, exist_ok=True)
        self.root.mkdir(parents=True, exist_ok=True)
        with (locks / (key + ".lock")).open("a+b") as lease:
            if lease.tell() == 0:
                lease.write(b"0")
                lease.flush()
            while not self.stop.is_set():
                lease.seek(0)
                try:
                    lock_file(lease)
                except OSError:
                    self.stop.wait(.15)
                else:
                    if self.valid_file(destination,marker):
                        return destination, False
                    self._convert(request,destination)
                    with destination.open("rb") as stream:
                        digest = hashlib.file_digest(stream,"sha256").hexdigest()
                    atomic_json(marker,dict(size=destination.stat().st_size,sha256=digest))
                    return destination, True
        raise ValueError("窗口已关闭")

    def _convert(self, request, destination):
        if not self.binary:
            raise ValueError("未找到当前 Blender 程序")
        with tempfile.TemporaryDirectory(prefix="build-", dir=self.root.parent) as scratch:
            work = Path(scratch)
            input_path, output = work / "request.json", work / "asset.blend"
            input_path.write_text(json.dumps(request, ensure_ascii=True), encoding="utf8")
            log_path = work / "worker.log"
            environment = os.environ.copy()
            for kind in ("CONFIG", "DATAFILES", "SCRIPTS", "EXTENSIONS"):
                environment["BLENDER_USER_" + kind] = str(work / kind.lower())
            command = [
                self.binary, "--background", "--factory-startup", "--disable-autoexec",
                "--python-exit-code", "1", "--python", str(Path(__file__).resolve()),
                "--", str(self.cache), str(input_path), str(output),
            ]
            with log_path.open("wb") as log:
                child = subprocess.Popen(
                    command, stdout=log, stderr=subprocess.STDOUT, env=environment,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                while child.poll() is None:
                    if self.stop.wait(.2):
                        child.terminate()
                        child.wait()
                        raise ValueError("窗口已关闭")
            if child.returncode or not output.is_file() or not output.stat().st_size:
                for line in reversed(log_path.read_text(encoding="utf8", errors="replace").splitlines()):
                    if line.startswith("FAB_ASSET_ERROR="):
                        raise ValueError(json.loads(line.split("=", 1)[1]))
                raise ValueError("Blender 资产生成失败，请重试")
            os.replace(output, destination)


def asset_labels(request):
    source = request["source"]
    title = source.get("title") or Path(request["name"]).stem
    fmt = source.get("fmt", "")
    resolution = f'{source["k"]}K' if source.get("k") else ""
    spec = " ".join(part for part in (resolution, fmt) if part)
    label = f"{title} · {spec}" if spec else title
    return title, label.encode("utf8")[:63].decode("utf8", errors="ignore"), spec


def register(root, target=None):
    """Register only this Blender major version's library in the current preferences."""
    import bpy
    libraries = bpy.context.preferences.filepaths.asset_libraries

    def matching():
        return next((item for item in libraries if item.path and Path(item.path) == root), None)

    library = matching()
    if library is None:
        if "FINISHED" not in bpy.ops.preferences.asset_library_add(directory=str(root)):
            raise ValueError("无法注册 Blender 资产库")
        library = matching()
        if library is None:
            raise ValueError("无法注册 Blender 资产库")
        library.name = "Fab · Blender " + root.name
        library.import_method = "APPEND"
        bpy.context.preferences.is_dirty = True
    located = bool(target) and locate(library, target)
    return dict(library=library.name, located=located)


def locate(library, target):
    import bpy
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type != "FILE_BROWSER" or area.ui_type != "ASSETS":
                continue
            params = area.spaces.active.params
            if params is None:
                continue
            with bpy.context.temp_override(window=window, area=area):
                try:
                    params.asset_library_reference = library.name
                except TypeError:
                    params.asset_library_reference = "ALL"
                params.filter_search = target
                area.tag_redraw()
            return True
    return False


def _cleanup_dangling_images(scene_mod=None):
    import bpy
    from fab_shelf import scene as _scene_mod

    mod = scene_mod if hasattr(scene_mod, "_sanitize_broken_images") else _scene_mod
    for mat in bpy.data.materials:
        mod._sanitize_broken_images(mat)
    seen = set()
    for group in bpy.data.node_groups:
        if group in seen:
            continue
        seen.add(group)
        for node in group.nodes:
            if node.type == "TEX_IMAGE" and node.image is not None and not mod._is_usable_image(node.image):
                node.image = None
    for mat in bpy.data.materials:
        if not mat.node_tree:
            continue
        for node in mat.node_tree.nodes:
            if node.type == "TEX_IMAGE" and node.image is not None and not mod._is_usable_image(node.image):
                node.image = None
    for img in list(bpy.data.images):
        if not img.users:
            bpy.data.images.remove(img)


def build(cache, request, output):
    import bpy
    from fab_shelf import project_assets, scene, storage

    if request["mode"] not in (0, 1):
        raise ValueError("Blender 资产库支持静态模型和 PBR 材质")
    for obj in list(bpy.data.objects):
        bpy.data.objects.remove(obj, do_unlink=True)
    originals = request.get("originalFiles", ())
    members = list(dict.fromkeys([*request["files"], *originals]))
    checks = {}
    paths = storage.stage(cache, output.parent / "files", dict(request, files=members),
                          project_layout=False, checks=checks)
    staged = dict(zip(members, paths))
    selected = [staged[member] for member in request["files"]]
    att_paths = []
    att_records = {}
    slot_paths = {}
    for att in request.get("attachments", ()):
        att_files = att.get("files") or []
        if not att_files:
            continue
        att_checks = {}
        att_req = dict(hash=att["hash"], name=att.get("name", ""), files=att_files, mode=1,
                       source=att.get("source") or {})
        att_staged = storage.stage(cache, output.parent / "files", att_req, project_layout=False, checks=att_checks)
        by_member = dict(zip(att_files, att_staged))
        for slot, names in att.get("slotFiles", {}).items():
            slot_paths.setdefault(slot, []).extend(by_member[name] for name in names)
        for member, p in zip(att_files, att_staged):
            att_paths.append(p)
            att_records[storage.resolved_path(p)] = (
                att.get("source") or {"hash": att["hash"], "name": att.get("name", "")},
                member,
                att_checks.get(member),
            )
    source = project_assets.model_source(request["source"].copy(), request["files"])
    recipe = request.get("recipe")
    verified_size = scene.expected_texture_size(source)
    uid = source.get("uid")
    if uid:
        source["url"] = "https://www.fab.com/listings/" + str(uuid.UUID(uid))
    origin = "Quixel Bridge · " + source["quixel_id"] if source.get("bridge") else source.get("url")
    title, label, spec = asset_labels(request)
    fmt = source.get("fmt", "")
    outcomes = {}
    try:
        if request["mode"] == 0:
            objects = scene.import_files(
                bpy.context, [*selected, *att_paths], 0, title,
                recipe=recipe, original_images=tuple(staged[member] for member in originals),
                outcomes=outcomes, companion=bool(att_paths or request.get("bridgeTextureVariant")), slot_paths=slot_paths,
                primary_images=[p for p in selected if p.suffix.lower() in storage.IMAGES] if att_paths else None,
            )
            if (not any(obj.type == "MESH" for obj in objects)
                    or any(obj.type not in {"MESH", "EMPTY"} or obj.animation_data for obj in objects)
                    or bpy.data.actions):
                raise ValueError("资产库首版仅支持静态模型")
            if len(objects) == 1:
                asset = objects[0]
            else:
                asset = bpy.data.collections.new(label)
                bpy.context.scene.collection.children.link(asset)
                for obj in objects:
                    asset.objects.link(obj)
                    for previous in list(obj.users_collection):
                        if previous != asset:
                            previous.objects.unlink(obj)
        else:
            objects = []
            asset = scene.build_material(title, [*selected, *att_paths], False, recipe=recipe)
            if not any(scene._is_usable_image(n.image) for n in scene.material_image_nodes(asset.node_tree)):
                raise ValueError("材质缺少可用的贴图")
            outcomes[asset] = {
                "policy": "rebuilt",
                "channels": scene._material_used_channels(asset),
                "mapping": bool(recipe and recipe.get("mapping")),
            }

        _cleanup_dangling_images(scene)

        tag = json.dumps(source, ensure_ascii=True)
        for block in [*objects, *bpy.data.materials, asset]:
            block["fab_source"] = tag
        effective_recipe = project_assets.material_recipe(request)
        for mat in bpy.data.materials:
            outcome = outcomes.get(mat)
            if outcome:
                if outcome["policy"] == "rebuilt":
                    applied = dict(effective_recipe or {})
                    applied.update(
                        builderVersion=project_assets._BUILDER_VERSION,
                        materialPolicy="rebuilt",
                        mapping=outcome["mapping"],
                        channels=outcome["channels"],
                    )
                    mat["fab_recipe"] = json.dumps(applied, sort_keys=True)
                else:
                    mat["fab_recipe"] = json.dumps(
                        dict(builderVersion=project_assets._BUILDER_VERSION, materialPolicy=outcome["policy"]),
                        sort_keys=True,
                    )
            elif effective_recipe and effective_recipe.get("materialPolicy") == "preserve":
                mat["fab_recipe"] = json.dumps(effective_recipe, sort_keys=True)

        members_by_location = {storage.resolved_path(path): member for member, path in staged.items()}
        for image in bpy.data.images:
            if not image.users or image.source != "FILE":
                continue
            if image.packed_file:
                continue
            location = storage.resolved_path(bpy.path.abspath(image.filepath))
            member = members_by_location.get(location)
            img_source, img_check = source, checks.get(member)
            if member is None and location in att_records:
                img_source, member, img_check = att_records[location]
            if member is None or not storage.fs_path(location).is_file() or min(image.size) <= 0:
                raise ValueError("缺少可打包的贴图 · " + location.name)
            # Packing in an unsaved worker document needs an absolute source path.
            image.filepath = str(storage.fs_path(location))
            image.pack()
            if not image.packed_file:
                raise ValueError("无法打包贴图 · " + location.name)
            image.filepath = "//" + location.name
            project_assets._remember_image(image, img_source, member, img_check)

        asset.name = label
        asset.asset_mark()
        metadata = asset.asset_data
        metadata.description = "\n".join(v for v in (origin, spec) if v)
        origin_tag = "Bridge" if source.get("bridge") else "Fab"
        for tag_name in dict.fromkeys(v for v in (origin_tag, fmt, f'{source["k"]}K' if source.get("k") else "") if v):
            metadata.tags.new(tag_name)
        preview_id = "bridge:" + source["quixel_id"] if source.get("bridge") else uid or request["hash"]
        key = hashlib.sha256(preview_id.encode()).hexdigest()
        preview = cache / "previews" / (key + ".img")
        if preview.is_file():
            try:
                with bpy.context.temp_override(id=asset):
                    bpy.ops.ed.lib_id_load_custom_preview(filepath=str(preview))
            except RuntimeError:
                pass
        if not asset.preview or not asset.preview.image_size[0]:
            asset.asset_generate_preview()
        bpy.ops.wm.save_as_mainfile(filepath=str(output), compress=True)
    except BaseException:
        output.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    cache_arg, request_arg, output_arg = map(Path, sys.argv[sys.argv.index("--") + 1:])
    try:
        build(cache_arg, json.loads(request_arg.read_text(encoding="utf8")), output_arg)
    except (OSError, ValueError, RuntimeError) as error:
        print("FAB_ASSET_ERROR=" + json.dumps(str(error), ensure_ascii=True), flush=True)
        raise
