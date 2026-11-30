"""Opt-in Windows acceptance: click a real owned M1911 card, check material sockets and reopen offline."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch
import zipfile

import addon_utils
import bpy


UID = "77247d26-33a3-4dba-a840-7a7d8c92bb9c"
ROLES = {"Base Color": "BaseColor", "Normal": "Normal", "Roughness": "Roughness", "Metallic": "Metallic"}
CLICK = """
(async()=>{
 const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
 const wait=async(test,msg)=>{const end=performance.now()+65000;while(performance.now()<end){if(test())return test();await sleep(50)}throw Error(msg)};
 await sleep(300);
 const local=await wait(()=>document.querySelector('#scope [data-scope="local"]'),"local tab");
 local.click();
 const tile=await wait(()=>[...document.querySelectorAll(".card:not([data-preview])")].find(e=>e.dataset.uid==="LISTING"),"downloaded card");
 const primary=await wait(()=>tile.querySelector(".actions .primary"),"card action");
 await rpc("qaClick",{label:primary.textContent});
 primary.click();
})().catch(e=>rpc("qaClick",{error:e.message}));
""".replace("LISTING", UID)


def slots(addon):
    result = {}
    mats = {m for ob in bpy.context.scene.objects if ob.type == "MESH" and ob.get("fab_source")
            for m in ob.data.materials if m and m.node_tree}
    for mat in mats:
        slot = re.sub(r"(?:\.\d+)+$", "", mat.name)
        output = addon.scene._active_output_node(mat.node_tree)
        bsdf = output.inputs["Surface"].links[0].from_node
        assert bsdf.type == "BSDF_PRINCIPLED", mat.name
        maps = {}
        for channel, role in ROLES.items():
            start = bsdf.inputs[channel].links[0].from_node
            upstream = addon.scene._reachable_upstream_nodes(mat.node_tree, [start])
            images = [n.image for _, n in upstream if n.type == "TEX_IMAGE" and n.image]
            assert len(images) == 1, (mat.name, channel)
            image = images[0]
            filename = Path(bpy.path.abspath(image.filepath))
            assert filename.is_file() and f"_{slot}_{role}" in filename.stem, (slot, channel, filename.name)
            assert bool(image.pixels[0] >= 0) and addon.scene._is_usable_image(image)
            assert tuple(image.size) == ((512, 512) if slot == "Ammo" else (2048, 2048))
            maps[channel] = list(image.size)
        assert not bsdf.inputs["Normal"].links[0].from_node.inputs["Strength"].is_linked
        result[slot] = maps
    assert set(result) == {"Ammo", "Barrel", "Frame", "Grip", "Mag", "Slide"}, sorted(result)
    return result


def run(root, source, package):
    checkout = Path(__file__).resolve().parent
    if package:
        import_dir = root/"installed"
        with zipfile.ZipFile(package) as z:
            z.extractall(import_dir)
    else:
        import_dir = checkout
    sys.path.insert(0, str(import_dir))
    bpy.context.preferences.use_preferences_save = False
    addon = addon_utils.enable("fab_shelf", default_set=True)
    assert Path(addon.__file__).resolve().parent == import_dir/"fab_shelf"
    assert addon.bl_info["version"] == (0, 15, 3)
    cache = root/"cache"
    cache.mkdir()
    prefs = json.loads((source/"preferences.json").read_text(encoding="utf-8-sig"))
    settings = dict(addon.gallery.network.DEFAULTS)
    settings.update({key:prefs[key] for key in ("apiRoute","fileRoute","proxy") if key in prefs})
    addon.gallery.catalog.atomic_json(cache/"preferences.json", settings)
    r = next(r for f in (source/"records").glob("*.json")
             if (r := json.loads(f.read_text(encoding="utf-8-sig"))).get("uid") == UID and r["name"].lower() == "fbx.zip")
    incoming = root/"sample.zip"
    shutil.copyfile(source/"packages"/r["hash"], incoming)
    addon.gallery.catalog.install_package(cache, incoming, r)
    project = root/"project"
    project.mkdir()
    saved = project/"material-check.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(saved))
    addon.prefs(bpy.context).cache = str(cache)
    host = root/"host"
    shutil.copytree(import_dir/"fab_shelf"/"runtime", host)
    html = host/"gallery"/"index.html"
    html.write_text(html.read_text(encoding="utf8").replace("</body>",'<script src="qa-click.js"></script></body>'), encoding="utf8")
    (host/"gallery"/"qa-click.js").write_text(CLICK, encoding="utf8")
    clicks, jobs, calls = [], [], []
    handle, api = addon.gallery.Gallery.handle, addon.gallery.Gallery.api

    def observe(self, q):
        if q["op"] == "qaClick":
            clicks.append(q.get("label") or ("ERROR "+q["error"]))
            return True
        if q["op"] == "variant":
            calls.append("variant")
        return handle(self, q)

    def readonly_api(self, q, *args, **kwargs):
        assert q["op"] not in {"submitFree","logout"}, "Unexpected account change"
        if q.get("op") in {"link","listingAccess"}:
            assert q["uid"] == UID
            calls.append(q["op"])
        return api(self, q, *args, **kwargs)

    def show():
        addon._session["proc"] = subprocess.Popen([str(host/"Gallery091.exe"),addon._session["box"].name,
            str(os.getpid()),str(cache),"0.15.3 QA",str(root/"gallery-profile")], creationflags=subprocess.CREATE_NO_WINDOW)

    with patch.object(addon, "show_gallery", show), patch.object(addon.gallery.Gallery,"api",readonly_api), patch.object(addon.gallery.Gallery,"handle",observe):
        try:
            assert bpy.ops.fabshelf.open() == {"FINISHED"}
            ctl = addon._session["gallery"]
            started = last_progress = time.monotonic()
            progress = None
            while time.monotonic()-last_progress < 180 and time.monotonic()-started < 1200:
                addon.tick()
                with ctl.lock:
                    jobs=[(j["file"]["name"],j["state"],j["error"],j.get("notice","")) for j in ctl.jobs.values()]
                    current = tuple((j["state"], j["done"]) for j in ctl.jobs.values())
                if current != progress:
                    progress, last_progress = current, time.monotonic()
                if any(j[1] in {"失败","待选择","已取消"} for j in jobs) or any(c.startswith("ERROR") for c in clicks):
                    raise AssertionError((clicks,jobs,addon._session.get("message")))
                if jobs and all(j[1]=="完成" for j in jobs) and any(o.get("fab_source") for o in bpy.context.scene.objects):
                    break
                time.sleep(.025)
            else:
                raise AssertionError(("timeout",clicks,jobs,progress,calls,addon._session.get("message")))
            assert len(clicks)==1 and calls.count("variant")==1 and calls.count("link")==1 and calls.count("listingAccess")==1, (clicks,calls)
            assert [j[0] for j in jobs]==["pbr_textures.zip"], jobs
            before=slots(addon)
            assert not any("height" in path.stem.lower() for path in (project/"Assets"/"Fab").rglob("*.png"))
            assert bpy.ops.wm.save_as_mainfile(filepath=str(saved))=={"FINISHED"}
        finally:
            addon.close_session()
    # The account helper is closed. All image paths must point into the project.
    for img in bpy.data.images:
        if img.get("fab_source"):
            assert Path(bpy.path.abspath(img.filepath)).resolve().is_relative_to(project.resolve())
    with patch.object(addon.gallery.Gallery,"api",side_effect=AssertionError("network used offline")):
        assert bpy.ops.wm.open_mainfile(filepath=str(saved))=={"FINISHED"}
        assert slots(addon)==before
    return dict(blender=bpy.app.version_string,clicks=clicks,requests=calls,jobs=[j[:2] for j in jobs],slots=before,offlineReopen=True)


if __name__ == "__main__":
    if "--live" not in sys.argv:
        raise SystemExit("Pass -- --live to use the signed-in Fab account and a disposable project")
    with tempfile.TemporaryDirectory(prefix="fab0153-live-",ignore_cleanup_errors=True) as directory:
        result=run(Path(directory),Path(os.environ["FAB_0153_CACHE"]),
                   os.environ.get("FAB_0153_PACKAGE"))
        if output := os.environ.get("FAB_0153_RESULT"):
            Path(output).write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf8")
        print("FAB_0153_LIVE",json.dumps(result,ensure_ascii=False))
