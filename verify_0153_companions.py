"""Blender integration tests for recovering missing model textures without a Fab connection.

Set FAB_COMPANION_TEST_CODE to test another checkout. Set FAB_COMPANION_PALLET_CACHE
to opt in to a read-only copy of the real Wood Pallet package.
"""
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import bpy

HERE = Path(__file__).resolve().parent
CODE = Path(os.environ.get("FAB_COMPANION_TEST_CODE", HERE)).resolve()
sys.path.insert(0, str(CODE))
from fab_shelf import catalog, gallery, network, project_assets, scene
from verify_012 import write_zip_package
from verify_0151 import _DownloadResponse, _make_fbx, _png_bytes, _zip_bytes


def output_images(material, channel):
    output = scene._active_output_node(material.node_tree)
    shader = output.inputs["Surface"].links[0].from_node
    assert shader.type == "BSDF_PRINCIPLED", material.name
    upstream = scene._reachable_upstream_nodes(material.node_tree, [link.from_node for link in shader.inputs[channel].links])
    return [node.image for _, node in upstream if node.type == "TEX_IMAGE" and scene._is_usable_image(node.image)]


def local_maps():
    return {
        f"Tool_Box_{slot}_{role}.png": _png_bytes(size, size, rgba)
        for slot, size, rgba in (("Body", 16, (170, 70, 20, 255)), ("Knob", 32, (20, 70, 170, 255)))
        for role in ("BaseColor", "Roughness")
    }


class Target:
    def __init__(self):
        self.latest = dict(document="project-A", scene="source-scene", window="source-window", selection=None)

    def capture(self, *, selection):
        return self.latest.copy()

    def close(self):
        self.latest.clear()


class CompanionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert Path(gallery.__file__).resolve().parent.parent == CODE, "Tested a different installed add-on"
        with tempfile.TemporaryDirectory(dir=HERE) as source:
            root = Path(source)

            def external(slot):
                def wire(mat):
                    image_path = root / f"PublisherReference{slot}.png"
                    image_path.write_bytes(_png_bytes())
                    image = bpy.data.images.load(str(image_path))
                    texture = mat.node_tree.nodes.new("ShaderNodeTexImage")
                    texture.image = image
                    shader = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
                    mat.node_tree.links.new(texture.outputs["Color"], shader.inputs["Base Color"])
                return wire

            fbx = _make_fbx(root/"model"/"Tool_Box.fbx", [(slot, external(slot)) for slot in ("Body", "Knob")])
            cls.fbx = fbx.read_bytes()
            glb = root/"Tool_Box.glb"
            assert bpy.ops.export_scene.gltf(filepath=str(glb), export_format="GLB") == {"FINISHED"}
            cls.glb = glb.read_bytes()
            def solid_blue(mat):
                shader = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
                shader.inputs["Base Color"].default_value = (.08, .24, .65, 1.0)
            mixed = _make_fbx(root/"solid"/"Tool_Box.fbx", [("Body", solid_blue), ("Knob", external("Knob"))])
            cls.solid_body = mixed.read_bytes()
            bpy.ops.wm.read_factory_settings(use_empty=True)

    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.project = self.root/"project"
        self.project.mkdir()
        box = self.root/"inbox"
        box.mkdir()
        self.target = Target()
        self.app = gallery.Gallery(self.root/"cache", box, project=str(self.project/"A.blend"),
                                   manage_auth=False, targets=self.target)
        self.app.remember_library_account("test-owner")
        self.offline = False
        self.files = {}
        self.reads = []
        self.calls = []
        self.block = None
        self.blocked = threading.Event()
        self.api_patch = patch.object(self.app, "api", self.api)
        self.file_patch = patch.object(gallery, "urlopen", self.transfer)
        self.api_patch.start()
        self.file_patch.start()
        self.addCleanup(self.api_patch.stop)
        self.addCleanup(self.file_patch.stop)
        self.addCleanup(self.close_app)
        self.uid = "owned-fictional-tool-box"
        self.main = self.put_package("Tool_Box.zip", {"Tool_Box.fbx": self.fbx}, "fbx", "Tool Box")
        refs, missing, slots = catalog.model_image_files(self.app.cache/"packages"/self.main["hash"], "Tool_Box.fbx", ["Tool_Box.fbx"])
        self.assertFalse(refs)
        self.assertEqual(set(slots), {"Body", "Knob"})
        self.assertEqual(set(missing), {"publisherreferencebody.png", "publisherreferenceknob.png"})

    def close_app(self):
        if self.block:
            self.block.set()
        self.app.close()
        self.app.join()

    def put_package(self, name, members, fmt, title):
        record = write_zip_package(self.app.cache, name, members, uid=self.uid, kind="3d-model", title=title, fmt=fmt)
        self.app.record_local(record)
        return record

    def offer(self, *names, maps=None):
        for name in names:
            self.files[name] = _zip_bytes(maps if maps is not None else local_maps())

    def api(self, q, *args, **kwargs):
        self.calls.append(q["op"])
        if self.offline:
            raise OSError("fixture offline")
        if q["op"] == "listingAccess":
            self.assertEqual(q["uid"], self.uid)
            files = [dict(uid=name, format="additional-files", name=name, bytes=len(blob)) for name, blob in self.files.items()]
            return dict(account="test-owner", listing=dict(uid=self.uid), status="owned", files=files)
        if q["op"] == "link":
            self.assertEqual((q["uid"], q["account"]), (self.uid, "test-owner"))
            self.assertIn(q["file"], self.files)
            return dict(url="https://fixture.invalid/"+q["file"])
        self.fail(f"Unexpected network operation {q['op']}")

    def transfer(self, request, *, timeout):
        name = request.full_url.removeprefix("https://fixture.invalid/")
        self.assertIn(name, self.files)
        self.reads.append(name)
        if self.block:
            self.blocked.set()
            if not self.block.wait(8):
                raise AssertionError("Fixture transfer timed out")
        return _DownloadResponse(self.files[name])

    def submit(self, record=None, recipe=None):
        record = record or self.main
        return self.app.handle(dict(op="variant", uid=record["uid"], selection=dict(
            mode="locked", localHash=record["hash"], modelTier="high", textureK=2),
            recipe=recipe or network.DEFAULT_IMPORT,
            **{"import": True}))

    def pick(self, prompt, option):
        return self.app.handle(dict(op="materialChoice", token=prompt["token"], choice=option,
                                    **({"job":prompt["job"]} if "job" in prompt else {})))

    def receipt(self):
        records = list(self.app.box.glob("*.json"))
        self.assertEqual(len(records), 1, records)
        result = json.loads(records[0].read_text(encoding="utf8"))
        records[0].unlink()
        self.assertEqual(result["hash"], self.main["hash"])
        return result

    def apply(self, receipt):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bpy.context.preferences.filepaths.save_version = 0
        bpy.context.preferences.filepaths.file_preview_type = "NONE"
        bpy.ops.wm.save_as_mainfile(filepath=str(self.project/"A.blend"))
        paths = project_assets.stage_request(self.app.cache, self.project, receipt)
        objects = project_assets.place(bpy.context, paths, receipt)
        materials = {mat for obj in objects if obj.type == "MESH" for mat in obj.data.materials if mat}
        return {re.sub(r"(?:\.\d+)+$", "", mat.name): mat for mat in materials}

    def check_slots(self, receipt):
        mats = self.apply(receipt)
        self.assertEqual(set(mats), {"Body", "Knob"})
        for slot in mats:
            for role in ("Base Color", "Roughness"):
                image, = output_images(mats[slot], role)
                size = 16 if slot == "Body" else 32
                self.assertEqual(tuple(image.size), (size, size))
                self.assertIn(slot, image.get("fab_member", ""))
                self.assertTrue(Path(bpy.path.abspath(image.filepath)).is_file())

    def await_job(self, file, *, prompt=False):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            job = self.app.jobs.get(file)
            if job and not job["active"]:
                if prompt and job["state"] == "待选择":
                    return job["confirmations"][0]
                if not prompt and job.get("receipt"):
                    return self.receipt()
                if job["state"] in {"已取消", "完成", "失败"}:
                    self.fail((job["state"], job.get("error"), job.get("notice")))
            time.sleep(.02)
        self.fail("Queue timed out")

    def test_unique_remote_two_slots_retry_uses_verified_download(self):
        self.offer("tool_pbr.zip", "tool_unreal_textures.zip")
        self.offer("Tool_Height.zip", maps={"Tool_Box_Body_Height.png":_png_bytes()})
        first = self.submit()
        self.assertEqual((first["state"], first["file"]), ("queued", "tool_pbr.zip"))
        request = self.await_job(first["file"])
        self.assertEqual(request["importTarget"]["document"], "project-A")
        self.assertEqual(self.reads, ["tool_pbr.zip"])
        self.check_slots(request)
        self.app.finish_import_intent(request["queueIntent"], False, "simulated downstream failure")
        self.offline = True
        self.app.handle(dict(op="control", action="resume", job=first["file"]))
        retry = self.await_job(first["file"])
        self.assertEqual(retry["attachments"], request["attachments"])
        self.assertEqual(self.reads, ["tool_pbr.zip"])
        self.check_slots(retry)
        self.app.finish_import_intent(retry["queueIntent"], True)
        self.assertEqual(self.app.jobs[first["file"]]["state"], "完成")

    def test_offline_geometry_requires_explicit_one_use_prompt(self):
        self.offline = True
        prompt = self.submit()
        self.assertEqual(prompt["state"], "textures")
        self.assertEqual({o["id"] for o in prompt["options"]}, {"retry","localFile","geometry"})
        self.assertFalse(list(self.app.box.glob("*.json")))
        with self.assertRaises(ValueError):
            self.pick(prompt, "does-not-exist")
        retry = self.pick(prompt, "retry")
        self.assertNotEqual(retry["token"], prompt["token"])
        with self.assertRaises(ValueError):
            self.pick(prompt, "geometry")
        self.pick(retry, "geometry")
        with self.assertRaises(ValueError):
            self.pick(retry, "geometry")
        req = self.receipt()
        self.assertEqual(req["files"], ["Tool_Box.fbx"])
        self.assertFalse(req.get("attachments"))
        mats = self.apply(req)
        self.assertEqual(set(mats), {"Body","Knob"})
        self.assertFalse(any(output_images(mat, "Base Color") for mat in mats.values()))
        self.assertFalse(self.reads)

    def test_pending_choices_do_not_cross_account_or_project(self):
        self.offer("a_PBR.zip", "b_PBR.zip")
        old = self.submit()
        self.assertEqual(old["state"], "textures")
        keys = {o["label"]:o["id"] for o in old["options"]}
        self.assertIn("a_PBR.zip", keys)
        self.assertIn("b_PBR.zip", keys)
        self.app.remember_library_account("other-account")
        with self.assertRaises(ValueError):
            self.pick(old, keys["a_PBR.zip"])
        self.assertFalse(self.reads)
        self.app.remember_library_account("test-owner")
        newer = self.submit()
        self.target.latest = dict(self.target.latest, document="project-B")
        self.app.use_project(str(self.project/"B.blend"), first_save=False, document="project-B")
        with self.assertRaises(ValueError):
            self.pick(newer, "geometry")
        self.assertFalse(list(self.app.box.glob("*.json")))

    def test_switch_account_during_download(self):
        self.offer("PBR.zip")
        self.block = threading.Event()
        first = self.submit()
        self.assertTrue(self.blocked.wait(6))
        self.app.remember_library_account("other-account")
        self.block.set()
        deadline = time.monotonic() + 6
        while self.app.jobs[first["file"]]["active"] and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertEqual(self.app.jobs[first["file"]]["state"], "已取消")
        self.assertFalse(list(self.app.box.glob("*.json")))

    def test_join_inflight_attachment_keeps_first_scene_and_downloads_once(self):
        self.offer("PBR.zip")
        self.block = threading.Event()
        file, = gallery.supported_files([dict(uid="PBR.zip", format="additional-files", name="PBR.zip",
                                               bytes=len(self.files["PBR.zip"]))])
        self.app.enqueue(dict(uid=self.uid, file=file["uid"], k=file["k"]),
                         dict(asset=self.main, files=[file], account="test-owner"))
        self.assertTrue(self.blocked.wait(6))
        joined = self.submit()
        self.assertEqual(joined["state"], "queued")
        self.target.latest = dict(self.target.latest, scene="another-scene")
        with self.assertRaisesRegex(ValueError, "其他导入任务"):
            self.submit()
        self.block.set()
        request = self.await_job(joined["file"])
        self.assertEqual(request["importTarget"]["scene"], "source-scene")
        self.assertEqual(self.reads, ["PBR.zip"])
        self.check_slots(request)

    def test_ambiguous_slot_select_once_and_use_chosen_set(self):
        maps = local_maps()
        for name in list(maps):
            if "_Body_" in name:
                blob = maps.pop(name)
                maps["Green/"+name] = blob
                maps["Red/"+name] = _png_bytes(16, 16, (240, 30, 15, 255))
        self.offer("tool_PBR.zip", maps=maps)
        result = self.submit()
        prompt = self.await_job(result["file"], prompt=True)
        self.assertIn("Body", prompt["message"])
        self.assertFalse(list(self.app.box.glob("*.json")))
        green, = [o for o in prompt["options"] if "Green/" in o["label"]]
        self.pick(prompt, green["id"])
        with self.assertRaises(ValueError):
            self.pick(prompt, green["id"])
        req = self.receipt()
        mats = self.apply(req)
        green_image, = output_images(mats["Body"], "Base Color")
        knob_image, = output_images(mats["Knob"], "Base Color")
        self.assertIn("Green/", green_image["fab_member"])
        self.assertIn("Knob", knob_image["fab_member"])
        self.app.finish_import_intent(req["queueIntent"], True)

    def test_partial_slot_coverage_reports_remaining_slot(self):
        maps = {n:b for n,b in local_maps().items() if "_Body_" in n}
        self.offer("partial_PBR.zip", maps=maps)
        result = self.submit()
        self.assertEqual(result["state"], "queued")
        job = self.app.jobs[result["file"]]
        deadline = time.monotonic() + 8
        while (job["active"] or job["state"] in {"等待","下载中"}) and not job.get("receipt") and time.monotonic()<deadline:
            time.sleep(.02)
        self.assertEqual(job["state"], "待选择", f"Missing Knob was reported as {job['state']}, receipt={bool(job.get('receipt'))}")
        prompt = job["confirmations"][0]
        self.assertIn("Knob", prompt["message"])
        self.assertFalse(list(self.app.box.glob("*.json")))

    def test_authored_solid_slot_survives_repair_to_other_slot(self):
        self.main = self.put_package("Solid_Body.zip", {"Tool_Box.fbx":self.solid_body}, "fbx", "Tool Box")
        self.offer("PBR.zip", maps={n:b for n,b in local_maps().items() if "_Knob_" in n})
        result = self.submit()
        mats = self.apply(self.await_job(result["file"]))
        self.assertFalse(output_images(mats["Body"], "Base Color"))
        output = scene._active_output_node(mats["Body"].node_tree)
        shader = output.inputs["Surface"].links[0].from_node
        color = shader.inputs["Base Color"].default_value
        self.assertGreater(color[2], color[0]*1.4)
        knob, = output_images(mats["Knob"], "Base Color")
        self.assertIn("Knob", knob["fab_member"])

    def test_main_package_keeps_present_authored_image_while_acquiring_other_slot(self):
        main_files = {"Tool_Box.fbx": self.fbx, "PublisherReferenceBody.png": _png_bytes(64,64)}
        self.main = self.put_package("Includes_Body.zip", main_files, "fbx", "Tool Box")
        self.offer("PBR.zip", maps={n:b for n,b in local_maps().items() if "_Knob_" in n})
        result = self.submit()
        mats = self.apply(self.await_job(result["file"]))
        body, = output_images(mats["Body"], "Base Color")
        knob, = output_images(mats["Knob"], "Base Color")
        self.assertEqual(body["fab_member"], "PublisherReferenceBody.png")
        self.assertEqual(tuple(body.size), (64, 64))
        self.assertIn("Knob", knob["fab_member"])

    def test_cancelled_then_selected_local_texture_package_works_offline(self):
        self.offline = True
        prompt = self.submit()
        q = dict(op="materialChoice", token=prompt["token"], choice="localFile")
        with self.assertRaises(ValueError):
            self.app.handle(q)
        self.assertFalse(list(self.app.box.glob("*.json")))
        chosen = self.root/"hand-picked-textures.zip"
        chosen.write_bytes(_zip_bytes(local_maps()))
        self.app.handle(dict(q, path=str(chosen)))
        self.check_slots(self.receipt())
        self.assertEqual(self.reads, [])

    def test_explicit_height_downloads_separate_channel_file(self):
        self.offer("core_pbr.zip")
        self.offer("Tool_Height.zip", maps={f"Tool_Box_{slot}_Height.png": _png_bytes(edge,edge)
                                            for slot,edge in (("Body",16),("Knob",32))})
        opted = dict(network.DEFAULT_IMPORT, channels=[*network.DEFAULT_CHANNELS,"Height"], heightMode="bump")
        result = self.submit(recipe=opted)
        self.assertEqual(result["state"], "queued")
        deadline = time.monotonic() + 8
        while not list(self.app.box.glob("*.json")) and time.monotonic()<deadline:
            time.sleep(.02)
        req = self.receipt()
        self.assertCountEqual(self.reads, ["core_pbr.zip","Tool_Height.zip"])
        mats = self.apply(req)
        for slot, mat in mats.items():
            output = scene._active_output_node(mat.node_tree)
            shader = output.inputs["Surface"].links[0].from_node
            bump = shader.inputs["Normal"].links[0].from_node
            self.assertEqual(bump.type, "BUMP")
            height = bump.inputs["Height"].links[0].from_node.image
            self.assertIn(slot+"_Height", height["fab_member"])

    def test_enable_height_after_the_core_pack_is_cached(self):
        self.put_package("core_pbr.zip", local_maps(), "additional-files", "Tool Box")
        self.offer("Tool_Height.zip", maps={f"Tool_Box_{slot}_Height.png": _png_bytes(edge,edge)
                                            for slot,edge in (("Body",16),("Knob",32))})
        opts = dict(network.DEFAULT_IMPORT, channels=[*network.DEFAULT_CHANNELS,"Height"], heightMode="bump")
        self.assertEqual(self.submit(recipe=opts)["state"], "queued")
        deadline = time.monotonic() + 8
        while not list(self.app.box.glob("*.json")) and time.monotonic() < deadline:
            time.sleep(.02)
        request = self.receipt()
        self.assertEqual(self.reads, ["Tool_Height.zip"])
        for mat in self.apply(request).values():
            shader = scene._active_output_node(mat.node_tree).inputs["Surface"].links[0].from_node
            self.assertEqual(shader.inputs["Normal"].links[0].from_node.type, "BUMP")

    def test_complete_glb_keeps_embedded_images_offline(self):
        self.main = self.put_package("Embedded.zip", {"Tool_Box.glb": self.glb}, "glb", "Tool Box embedded")
        self.offline = True
        result = self.submit()
        self.assertEqual(result["state"], "cached")
        mats = self.apply(self.receipt())
        self.assertEqual(set(mats), {"Body","Knob"})
        for mat in mats.values():
            image, = output_images(mat, "Base Color")
            self.assertTrue(image.packed_file)
        self.assertEqual(self.calls, [])

    @unittest.skipUnless(os.environ.get("FAB_COMPANION_PALLET_CACHE"), "read-only Wood Pallet fixture not configured")
    def test_existing_wood_pallet_maps_offline(self):
        source = Path(os.environ["FAB_COMPANION_PALLET_CACHE"])
        records = (json.loads(p.read_text(encoding="utf-8-sig")) for p in (source/"records").glob("*.json"))
        record = next(r for r in records if r.get("title")=="Wood Pallet" and r.get("name","").casefold()=="wood-pallet.zip")
        incoming = self.root/"wood-pallet.zip"
        incoming.write_bytes((source/"packages"/record["hash"]).read_bytes())
        self.main = catalog.install_package(self.app.cache, incoming, record)
        self.app.record_local(self.main)
        self.offline = True
        result = self.submit()
        self.assertEqual(result["state"], "cached")
        mats = self.apply(self.receipt())
        for role in ("Base Color","Normal","Metallic","Roughness"):
            self.assertTrue(any(output_images(mat, role) for mat in mats.values()), role)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(CompanionsTest)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise RuntimeError(f"Companion acceptance failed on Blender {bpy.app.version_string}")
    print("FAB_0153_COMPANIONS_PASS", bpy.app.version_string, result.testsRun, "skipped", len(result.skipped))
