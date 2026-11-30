"""Exercise Bridge cards in Windows WebView2 and Blender. Optionally pass an existing Bridge index after --."""
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from unittest.mock import patch
from zipfile import ZipFile

import addon_utils
import bpy

sys.path.insert(0, str(Path(__file__).resolve().parent))
if os.environ.get("FAB_TEST_ARCHIVE"):
    package = tempfile.TemporaryDirectory(prefix="bridge-package-", ignore_cleanup_errors=True)
    with ZipFile(os.environ["FAB_TEST_ARCHIVE"]) as archive:
        archive.extractall(package.name)
    sys.path.insert(0, package.name)
import fab_shelf as addon
from fab_shelf import bridge, catalog, gallery, project_assets
from verify_012 import png_bytes
from verify_window import prepare_host


UI = """
const tile=id=>document.querySelector('.card[data-uid="bridge:'+id+'"]:not([data-preview])');
async function until(test, what) {
  const end=performance.now()+18000;
  while(performance.now()<end) {
    if(await test())return;
    await new Promise(done=>setTimeout(done,80));
  }
  throw Error(what+" / "+document.querySelector("#toast").textContent);
}
async function exerciseBridge() {
  await until(()=>document.querySelector('#scope [data-scope="local"]'), "Missing local tab");
  document.querySelector('#scope [data-scope="local"]').click();
  document.querySelector('#localSources [data-source="bridge"]').click();
  const cards=()=>[tile(material),tile(mesh)];
  const decoded=()=>cards().every(c=>c && c.querySelector("img").naturalWidth>0 &&
                                     c.querySelector("img").src.endsWith(".img"));
  await until(decoded, "Cold covers did not decode");
  if(tile(material).querySelector(".bridge-levels select") ||
     tile(material).querySelector(".bridge-levels").textContent!=="2K") throw Error("Unexpected material variants");
  tile(material).querySelector(".primary").click();
  await until(async()=>(await rpc("verifyBridgeApplied")).material, "Direct material import did not apply");
  const lod=tile(mesh).querySelector(".bridge-levels select");
  if(!lod || [...lod.options].map(o=>o.text).join(",")!=="LOD 0,LOD 1") throw Error("Wrong geometry list");
  lod.selectedIndex=1;
  lod.dispatchEvent(new Event("change"));
  tile(mesh).querySelector(".options").click();
  await until(()=>document.querySelector("#inspect .bridge-specs select")?.selectedOptions[0]?.text.includes("LOD 1"),
              "Details lost the card's selected LOD");
  document.querySelector("#inspect header button").click();
  tile(mesh).querySelector(".primary").click();
  await until(async()=>(await rpc("verifyBridgeApplied")).model,"Direct LOD1 import did not apply");
  const before=tile(mesh);
  document.querySelector("#query").value="no-such-bridge-result";
  document.querySelector("#query").dispatchEvent(new Event("input"));
  await until(()=>!before.isConnected,"Old model card remained mounted");
  document.querySelector("#query").value="";
  document.querySelector("#query").dispatchEvent(new Event("input"));
  await until(()=>decoded() && cards().every(c=>c.asset.thumb.endsWith(".img")), "Warm covers did not decode");
  await rpc("verifyBridgeUnplug");
  await until(()=>cards().every(c=>c && c.querySelector(".primary").textContent===tr("重新定位")),
              "Cards did not react to the disconnected source");
  if(!decoded()) await until(decoded,"Cached covers disappeared after unplugging");
  tile(mesh).querySelector(".primary").click();
  await until(()=>document.querySelector("#bridgeLibrary").open && !document.querySelector("#bridgeRelocate").hidden,
              "Relocate action did not open");
  return {cold:true,warm:true,single:"2K",geometry:"LOD1",unplugged:true};
}
exerciseBridge().then(result=>chrome.webview.postMessage({op:"verifyBridgeDone",result}),
                      e=>chrome.webview.postMessage({op:"verifyBridgeDone",error:e.message}));
"""


def verify_existing_covers(cache, source_index, records):
    cache.mkdir()
    shutil.copyfile(source_index, cache / bridge.INDEX_NAME)
    uids = {"bridge:" + item["id"] for item in records.values() if item.get("preview")}
    stamps = {}
    for warm in (False, True):
        library = bridge.BridgeLibrary(cache, threading.Event())
        for uid in uids:
            address = library.cover(uid)
            path = library.cover_path(uid)
            assert address == library.cached_cover(uid) and address.endswith("/" + path.name)
            if warm:
                assert path.stat().st_mtime_ns == stamps[uid], uid
            else:
                stamps[uid] = path.stat().st_mtime_ns
            image = bpy.data.images.load(str(path), check_existing=False)
            try:
                assert min(image.size) > 0 and image.pixels[0] >= 0, uid
            finally:
                bpy.data.images.remove(image)
    print("BRIDGE_0153_FULL_COVERS", len(uids), "cold and warm decoded", flush=True)


def prepare_index(work, source_index):
    cache, drive = work/"cache", work/"drive"
    cache.mkdir()
    drive.mkdir()
    if source_index:
        index = bridge.read_index(source_index)
        verify_existing_covers(work / "all-covers", source_index, index["records"])
        records = {}
        for key, rec in index["records"].items():
            if rec["title"] not in {"Broken Board Pieces", "Chain Link"}:
                continue
            folder = Path(key).parent
            shutil.copytree(Path(index["root"])/folder, drive/folder)
            records[key] = rec
        assert len(records) == 2
        material, = (rec["id"] for rec in records.values() if rec["kind"] == "material")
        model, = (rec["id"] for rec in records.values() if rec["kind"] == "3d-model")
        catalog.atomic_json(cache/bridge.INDEX_NAME, dict(index, root=str(drive), roots=[str(drive)], records=records))
        print("BRIDGE_EXISTING_INDEX", len(index["records"]), "records; selected", material, model, flush=True)
    else:
        material, model = "qa-material", "qa-model"
        for uid, kind in ((material, "surface"), (model, "3d")):
            folder = drive/uid
            folder.mkdir()
            (folder/(uid+".json")).write_text(json.dumps(dict(id=uid, name=uid, categories=[kind])), encoding="utf8")
            (folder/(uid+"_2K_Albedo.png")).write_bytes(png_bytes(2048, 2048))
            (folder/(uid+"_Preview.png")).write_bytes(png_bytes())
        for lod in (0, 1):
            bpy.ops.export_scene.fbx(filepath=str(drive/model/f"{model}_LOD{lod}.fbx"), use_selection=True)
        library = bridge.BridgeLibrary(cache, threading.Event())
        library.start(drive)
        library.worker.join(30)
        assert library.status()["assets"] == 2
    return cache, drive, material, model


def run(work, source_index):
    cache, drive, material, model = prepare_index(work, source_index)
    script = "const material="+json.dumps(material)+",mesh="+json.dumps(model)+";\n"+UI
    host = prepare_host(work, runtime=Path(addon.__file__).parent/"runtime", script=script)
    addon.prefs(bpy.context).cache = str(cache)
    receiver = bpy.context.active_object
    project = work/"project"
    project.mkdir()
    bpy.ops.wm.save_as_mainfile(filepath=str(project/"bridge.blend"))
    applied = dict(material=False,model=False)
    report = work/"report.json"

    def api(_controller, query, *args, **kwargs):
        if query["op"] == "account":
            return dict(uid="fixture", name="Offline fixture")
        if query["op"] == "library":
            return dict(items=[], next="")
        if query["op"] == "presence":
            return dict(found=[])
        if query["op"] == "taxonomy":
            return dict(tree={}, types={})
        raise AssertionError("Unexpected Fab request "+query["op"])

    def command(role, *args):
        assert role=="gallery"
        return [str(host),*args,str(work/"profile")]

    with (patch.object(addon,"host_command",command), patch.object(gallery.Gallery,"launch_auth"),
          patch.object(gallery.Gallery,"api",api)):
        ctl = proc = None
        try:
            assert "FINISHED" in bpy.ops.fabshelf.open()
            ctl,proc = addon._session["gallery"],addon._session["proc"]
            handle = ctl.handle

            def checked(query):
                if query["op"] == "verifyBridgeApplied":
                    return applied.copy()
                if query["op"] == "verifyBridgeUnplug":
                    drive.rename(work/"unmounted")
                    return True
                if query["op"] == "verifyBridgeDone":
                    catalog.atomic_json(report, query)
                    return True
                return handle(query)

            ctl.handle = checked
            deadline=time.monotonic()+80
            while not report.exists() and proc.poll() is None and time.monotonic()<deadline:
                addon.tick()
                mat = receiver.active_material
                if not applied["material"] and mat and project_assets.reference(mat).get("quixel_id")==material:
                    images = [n.image for n in project_assets.texture_nodes(mat)]
                    assert images and all(tuple(image.size)==(2048,2048) for image in images)
                    assert all(Path(bpy.path.abspath(image.filepath)).is_relative_to(project) for image in images)
                    applied["material"]=True
                if not applied["model"]:
                    for obj in bpy.context.scene.objects:
                        src=project_assets.reference(obj)
                        if obj.type=="MESH" and src.get("quixel_id")==model:
                            assert src["bridgeLod"]==1 and src["modelMember"].lower().endswith("lod1.fbx")
                            assert len(obj.data.vertices)>0
                            applied["model"]=True
                time.sleep(.04)
            assert report.is_file(), (proc.poll(), applied, addon._session.get("message"))
            result = json.loads(report.read_text(encoding="utf8"))
            assert not result.get("error"), (result, applied, addon._session.get("message"))
            assert all(applied.values()) and not ctl.jobs and not ctl.bridge.worker
            print("BRIDGE_0153_WEBVIEW_PASS",bpy.app.version_string,result["result"],flush=True)
        finally:
            addon.close_session()
            if proc and proc.poll() is None:
                proc.wait(timeout=8)
            if ctl:
                ctl.join()


if __name__=="__main__":
    resources = Path(os.environ["BLENDER_USER_RESOURCES"]).resolve()
    assert Path(bpy.utils.user_resource("CONFIG",create=True)).resolve().is_relative_to(resources)
    bpy.context.preferences.use_preferences_save=False
    addon_utils.enable("fab_shelf", default_set=True)
    args=sys.argv[sys.argv.index("--")+1:] if "--" in sys.argv else []
    with tempfile.TemporaryDirectory(prefix="bridge0153-",ignore_cleanup_errors=True) as directory:
        run(Path(directory),Path(args[0]) if args else None)
