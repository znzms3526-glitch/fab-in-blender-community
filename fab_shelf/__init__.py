bl_info = {
    "name": "Fab in Blender · Fab 资产库",
    "author": "Fab Shelf",
    "version": (0, 15, 5),
    "blender": (4, 1, 1),
    "location": "3D 视图 > N 面板 > Fab",
    "description": "在副屏浏览 Fab，下载资产并导入工程或 Blender 资产库",
    "category": "Import-Export",
}

from concurrent.futures import Future, ThreadPoolExecutor
from array import array
from collections import OrderedDict
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from .desktop import host_command
import tempfile
import threading
import time
import uuid

import bpy
from bpy.app.handlers import persistent

from . import scene, storage, gallery, project_assets, webview_runtime, asset_library, bridge

_session = {}
_task = None
_pool = None


def prefs(context):
    return context.preferences.addons[__package__].preferences


class FAB_Preferences(bpy.types.AddonPreferences):
    bl_idname = __package__
    cache: bpy.props.StringProperty(name="共享下载库", subtype="DIR_PATH",
        default=str(Path.home() / "FabShelfCache"))

    def draw(self, context):
        draw_download_library(self.layout, context)


def note(message):
    _session["message"] = str(message)

    if "box" in _session:
        try:
            file = Path(_session["box"].name) / "status.txt"
            tmp = file.with_suffix(".tmp")
            tmp.write_text(str(message), encoding="utf8")
            os.replace(tmp, file)
        except OSError:
            pass
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == "VIEW_3D":
                area.tag_redraw()


@persistent
def close_session(*args):
    global _task, _pool
    project_assets.rotate_target_runtime()
    if bpy.app.timers.is_registered(finish_runtime_setup):
        bpy.app.timers.unregister(finish_runtime_setup)
    if _pool:
        _pool.shutdown(wait=False, cancel_futures=True)
        _pool = None
    _task = None
    release_window()
    _session.clear()


def release_window():
    controller=_session.pop("gallery",None)
    if controller:controller.close()
    children=[]
    for key in ("auth","proc"):
        child=_session.pop(key,None)
        if child:
            children.append(child)
            if child.poll() is None:child.terminate()
    box=_session.pop("box",None)
    closed = Future()
    def finish():
        try:
            for child in children:
                if child.poll() is None:
                    try:child.wait(timeout=3)
                    except subprocess.TimeoutExpired:child.kill();child.wait()
            if controller:controller.join()
            if box:box.cleanup()
        except Exception as exc:
            closed.set_exception(exc)
        else:
            closed.set_result(None)
    if controller or box or children:
        threading.Thread(target=finish,name="FabShelf cleanup",daemon=True).start()
    else:
        closed.set_result(None)
    return closed


def gallery_target_label():
    scene_uid = _session["scene_uid"]
    scene = next((item for item in bpy.data.scenes if item.session_uid == scene_uid), None)
    return (Path(bpy.data.filepath).name or "未保存工程") + " › " + (scene.name if scene else "原场景已移除")


def show_gallery():
    target=gallery_target_label()
    _session["proc"]=subprocess.Popen(host_command("gallery",_session["box"].name,str(os.getpid()),str(_session["cache"]),target))


def start_gallery(cache, scope, window, scene_uid, *, settings=None, switching_from=None):
    box = tempfile.TemporaryDirectory(prefix="FabShelf-")
    _session.update(cache=cache, box=box, window=window, scene_uid=scene_uid)
    sync_document()
    adopt_closed_queues(cache)
    _session["gallery"] = gallery.Gallery(cache, Path(box.name), scope, manage_auth=True,
                                         settings=settings, switching_from=switching_from,
                                         targets=ImportTargets(window, scene_uid))
    _session["gallery"].targets.watch_selection()
    if not bpy.data.filepath:
        _session.setdefault("unsaved_journals", set()).add(_session["gallery"].journal)
    show_gallery()
    sync_project_state()


def save_cache_preference(context, cache):
    preferences = prefs(context)
    before = preferences.cache
    preferences.cache = str(cache)
    try:
        if "FINISHED" not in bpy.ops.wm.save_userpref():
            raise RuntimeError("无法保存 Blender 首选项")
    except Exception:
        preferences.cache = before
        raise


def request_cache_change(context, directory):
    if _session.get("cache_switch"):
        raise ValueError(gallery.CACHE_SWITCH_MESSAGE)
    controller = _session.get("gallery")
    if controller:
        if controller.request_cache_change(directory):
            note("现有任务完成后自动切换下载库")
    else:
        target = gallery.validate_cache_path(directory)
        gallery.cache_settings(target)
        save_cache_preference(context, target)
        note(f"Fab 下载库已切换 · {target}")


def begin_cache_switch(controller, change):
    target, settings = change
    process = _session.get("proc")
    switch = dict(source=controller.cache, target=target, settings=settings,
                  previous_settings=controller.settings, scope=controller.project_scope,
                  window=_session["window"], scene_uid=_session["scene_uid"],
                  reopen=process is not None and process.poll() is None)
    _session["cache_switch"] = switch
    _session.pop("cache_pending", None)
    switch["cleanup"] = release_window()
    note("正在切换 Fab 下载库…")


def commit_cache_switch(context, cache, settings):
    from .catalog import atomic_json
    path = storage.fs_path(cache / "preferences.json")
    try:
        previous = json.loads(path.read_text(encoding="utf8"))
    except FileNotFoundError:
        previous = None
    atomic_json(path, settings)
    try:
        save_cache_preference(context, cache)
    except Exception:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            atomic_json(path, previous)
        raise


def advance_cache_switch(context):
    switch = _session["cache_switch"]
    if cleanup := switch.get("cleanup"):
        if not cleanup.done():
            return
        del switch["cleanup"]
        try:
            cleanup.result()
        except Exception as exc:
            switch.setdefault("error", str(exc))
        if switch.get("error"):
            _session.pop("cache_switch")
            message = f"无法切换 Fab 下载库 · {switch['target']} · {switch['error']}"
            if switch["reopen"]:
                try:
                    start_gallery(switch["source"], switch["scope"], switch["window"], switch["scene_uid"],
                                  settings=switch["previous_settings"])
                except Exception as exc:
                    release_window()
                    message += f" · 原窗口重开失败 · {exc}"
            note(message)
            return
        try:
            if switch["reopen"]:
                start_gallery(switch["target"], switch["scope"], switch["window"], switch["scene_uid"],
                              settings=switch["settings"], switching_from=switch["source"])
                switch["deadline"] = time.monotonic() + 15
        except Exception as exc:
            switch["error"] = str(exc)
            switch["cleanup"] = release_window()
            return
    try:
        controller = _session.get("gallery")
        if switch["reopen"]:
            if _session["proc"].poll() is not None:
                raise RuntimeError("新 Fab 窗口启动失败")
            initial_scan = controller.local_ready
            if not controller.window_ready.is_set() or (initial_scan and not initial_scan.done()):
                if time.monotonic() < switch["deadline"]:
                    return
                raise RuntimeError("等待新 Fab 窗口启动超时")
            if initial_scan:
                initial_scan.result()
        commit_cache_switch(context, switch["target"], switch["settings"])
        if controller:
            controller.adopt_cache()
        _session.pop("cache_switch")
        note(f"Fab 下载库已切换 · {switch['target']}")
    except Exception as exc:
        switch["error"] = str(exc)
        switch["cleanup"] = release_window()


class FAB_OT_choose_download_library(bpy.types.Operator):
    bl_idname = "fabshelf.choose_download_library"
    bl_label = "更改 Fab 下载库"

    directory: bpy.props.StringProperty(subtype="DIR_PATH", options={"SKIP_SAVE"})

    def invoke(self, context, event):
        self.directory = str(download_directory(context))
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        try:
            request_cache_change(context, self.directory)
        except (OSError, RuntimeError, ValueError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        return {"FINISHED"}


def download_directory(context):
    controller = _session.get("gallery")
    switch = _session.get("cache_switch")
    return Path(switch["source"] if switch else controller.cache if controller else prefs(context).cache)


def project_import_directory():
    custom = project_assets.configured_directory()
    if custom:
        return Path(custom)
    return Path(bpy.data.filepath).parent / "Assets" / "Fab" if bpy.data.filepath else None


def draw_folder_path(layout, context, directory):
    # Blender truncates long labels, especially in the 3D View sidebar.
    from unicodedata import east_asian_width

    scale = max(1, context.preferences.system.ui_scale)
    font_size = context.preferences.ui_styles[0].widget.points
    columns = max(14, int((context.region.width / scale - 48) / (.7 * font_size)))
    line, used = "", 0
    for char in str(directory):
        width = 2 if east_asian_width(char) in ("W", "F") else 1
        if used + width > columns:
            layout.label(text=line, translate=False)
            line, used = "", 0
        line += char
        used += width
    layout.label(text=line, translate=False)


class FAB_OT_open_storage_folder(bpy.types.Operator):
    bl_idname = "fabshelf.open_storage_folder"
    bl_label = "打开素材目录 / Open Asset Folder"
    project: bpy.props.BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        directory = project_import_directory() if self.project else download_directory(context)
        if directory is None:
            self.report({"WARNING"}, project_text("请先保存工程", "Save the project first"))
            return {"CANCELLED"}
        try:
            storage.fs_path(directory).mkdir(parents=True, exist_ok=True)
            return bpy.ops.wm.path_open(filepath=str(directory))
        except (OSError, RuntimeError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}


def draw_download_library(layout, context):
    controller = _session.get("gallery")
    switch = _session.get("cache_switch")
    change = controller.cache_change if controller else None
    pending = switch["target"] if switch else change[0] if change else None
    box = layout.box()
    box.label(text=project_text("下载包位置 · 所有工程共用", "Download folder · All projects"))
    draw_folder_path(box, context, download_directory(context))
    if pending:
        box.label(text=project_text("待切换目录 · ", "Pending folder · ") + str(pending))
        box.label(text=project_text("现有任务完成后自动切换下载库", "Switches after current tasks finish"))
    actions = box.row(align=True)
    change_action = actions.row(align=True)
    change_action.enabled = not bool(pending)
    change_action.operator("fabshelf.choose_download_library", text=project_text("选择文件夹", "Choose folder"), icon="FILEBROWSER")
    actions.operator("fabshelf.open_storage_folder", text=project_text("打开", "Open"), icon="FILE_FOLDER")


@persistent
def resume_saved(*args):
    sync_project_state()
    if _session.get("held") and not bpy.app.timers.is_registered(tick):
        bpy.app.timers.register(tick,first_interval=0.1)

def adopt_closed_queues(cache=None):
    pending = _session.get("queue_adoptions", {})
    for journal, project in list(pending.items()):
        if cache is not None and journal.parent.parent != cache:
            continue
        try:
            if any(path.suffix == ".json" for path in journal.iterdir()):
                gallery.adopt_queue(journal, project)
        except OSError:
            continue
        del pending[journal]


def sync_document():
    path = os.path.normcase(bpy.data.filepath)
    previous = _session.get("document_path")
    controller = _session.get("gallery")
    if previous != path:
        if previous != "":
            _session["document"] = uuid.uuid4().hex
        if previous == "":
            pending = _session.setdefault("queue_adoptions", {})
            for journal in _session.pop("unsaved_journals", ()):
                if not controller or journal != controller.journal:
                    pending[journal] = bpy.data.filepath
            adopt_closed_queues()
        if switch := _session.get("cache_switch"):
            switch["scope"] = bpy.data.filepath or switch["scope"]
        _session["document_path"] = path
    if controller and path and controller.project_scope and os.path.normcase(controller.project_scope) != path:
        controller.use_project(bpy.data.filepath, first_save=controller.project_scope == "unsaved-" + _session["document"],
                               document=_session["document"])


def sync_project_state():
    sync_document()
    controller=_session.get("gallery")
    if not controller:return
    if controller.targets:
        controller.targets.update()
    controller.project_directory=project_assets.configured_directory()
    saved=bool(bpy.data.filepath)
    state=dict(saved=saved,waiting=0 if saved else len(_session.get("held",[])))
    if state==controller.project_state:return
    controller.project_state=state
    from .catalog import atomic_json
    atomic_json(controller.box/("out-"+os.urandom(8).hex()),dict(project=state))


def after_runtime(context, action):
    global _pool
    setup = _session.get("runtime_setup")
    if setup is None and (os.name != "nt" or webview_runtime.installed()):
        action(context)
        return
    if setup is None:
        if not _pool:
            _pool = ThreadPoolExecutor(max_workers=1)
        setup = _session["runtime_setup"] = dict(future=_pool.submit(webview_runtime.install_if_missing), actions=[])
        _session.pop("runtime_error", None)
        note("正在安装 Microsoft WebView2，完成后将自动打开 Fab 资产库…")
        bpy.app.timers.register(finish_runtime_setup, first_interval=.4)
    entry=(context.window, context.scene.session_uid, action)
    if entry not in setup["actions"]:
        setup["actions"].append(entry)


def finish_runtime_setup():
    setup=_session.get("runtime_setup")
    if not setup:return None
    if not setup["future"].done():return .4
    del _session["runtime_setup"]
    try:
        setup["future"].result()
    except Exception as e:
        _session["runtime_error"]=True
        note(e)
        return None
    for window,scene_uid,action in setup["actions"]:
        try:
            if window_matches_scene(window, scene_uid):
                with bpy.context.temp_override(window=window):
                    action(bpy.context)
        except (ValueError,OSError,RuntimeError,ReferenceError) as e:
            note(e)
    return None

class FAB_OT_open(bpy.types.Operator):
    bl_idname = "fabshelf.open"
    bl_label = "打开我的 Fab 库"

    def execute(self, context):
        if os.name != "nt" and sys.platform!="darwin":
            self.report({"ERROR"}, "支持 Windows x64 和 macOS Apple Silicon")
            return {"CANCELLED"}
        if _session.get("proc") and _session["proc"].poll() is None:
            self.report({"INFO"}, "此工程的 Fab 窗口已打开，请用 Alt+Tab 切换")
            return {"FINISHED"}
        try:
            after_runtime(context, open_gallery)
        except (RuntimeError,AttributeError,ValueError,OSError) as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        return {"FINISHED"}


def open_gallery(context):
    global _pool
    if _session.get("cache_switch"):
        raise ValueError(gallery.CACHE_SWITCH_MESSAGE)
    if _session.get("proc") and _session["proc"].poll() is None:return
    if _session.get("gallery"):
        show_gallery()
        return
    try:
        value = prefs(context).cache.strip()
        if not value or not Path(value).is_absolute():
            raise ValueError("请选择绝对路径作为共享下载库")
        cache = Path(value).resolve()
        cache.mkdir(parents=True, exist_ok=True)
        scene_uid = context.scene.session_uid
        sync_document()
        scope=bpy.data.filepath or ("unsaved-"+_session["document"])
        start_gallery(cache, scope, context.window, scene_uid)
        if not _pool:_pool=ThreadPoolExecutor(max_workers=1)
        if not bpy.app.timers.is_registered(tick):
            bpy.app.timers.register(tick, first_interval=0.4)
        note("Fab 窗口已打开")
    except (RuntimeError,AttributeError,ValueError,OSError):
        release_window()
        raise


def window_matches_scene(window, scene_uid):
    return (window is not None and window in list(bpy.context.window_manager.windows)
            and window.scene.session_uid == scene_uid)


def viewport(binding=None):
    if binding:
        if (binding["document"] != _session.get("document")
                or os.path.normcase(bpy.data.filepath) != _session.get("document_path")):
            raise ValueError("工程或场景发生改变，请从资产库重新发送")
        win = _session.get("target_windows", {}).get(binding["window"])
        scene_uid = binding["scene"]
    else:
        win, scene_uid = _session["window"], _session["scene_uid"]
    if not window_matches_scene(win, scene_uid):
        raise ValueError("目标窗口或场景已改变，请切回原场景")
    area = next((a for a in win.screen.areas if a.type=="VIEW_3D"), None)
    if area is None:
        raise ValueError("请在目标窗口打开 3D 视图")
    region = next(r for r in area.regions if r.type=="WINDOW")
    return dict(window=win, area=area, region=region)


def finish_receive(request, success, error=""):
    controller = request.get("_queue_controller")
    receipt = request.get("queueIntent")
    if not controller or not receipt:
        return
    try:
        controller.finish_import_intent(receipt, success, error, notice=request.get("_applied_notice", ""))
    except OSError as issue:
        note(issue)


def receive_pending(request):
    controller = request.get("_queue_controller")
    return not controller or controller.import_pending(request["queueIntent"])


class FAB_OT_import(bpy.types.Operator):
    bl_idname = "fabshelf.receive"
    bl_label = "导入准备好的 Fab 文件"
    bl_options = {"UNDO"}

    def execute(self, context):
        global _task
        if not _task or not _task.get("paths"):
            return {"CANCELLED"}
        request = _task["request"]
        if not receive_pending(request):
            _task = None
            return {"CANCELLED"}
        binding = request.get("importTarget")
        try:
            target_window = viewport(binding)["window"]
        except ValueError:
            target_window = None
        if (target_window is None or context.window != target_window or context.scene != context.window.scene
                or bpy.data.filepath != _task["blend"]):
            message = "工程或场景发生改变，请从资产库重新发送"
            self.report({"ERROR"}, message)
            _task = None
            finish_receive(request, False, message)
            return {"CANCELLED"}
        ids = {kind:set(getattr(bpy.data,kind)) for kind in ("objects","meshes","materials","images")}
        success = False
        error = ""
        try:
            if request.get("action")=="textures":
                result = apply_texture_upgrade(context, request, _task["paths"])
                success = "FINISHED" in result
                return result
            if request.get("action")=="repair":
                count=project_assets.repair_download(request,_task["paths"])
                note(f"已恢复 {count} 张工程贴图 · {request['name']}")
                success = True
                return {"FINISHED"}
            objs = project_assets.place(context,_task["paths"],request)
            material=next((obj.active_material for obj in objs if obj.active_material),None)
            if not objs and context.active_object:
                material=context.active_object.active_material
            _session["import_directory"]=imported_directory(material,_task["paths"])
            summary = request.get("_import_summary") or {}
            message = ("已导入活动集合 · " + context.view_layer.active_layer_collection.collection.name
                       if objs else "材质已导入 · " + request["name"])
            if specification := request.get("actualSpecNotice"):
                request["_applied_notice"] = specification + "，已导入"
            elif summary.get("fallback"):
                request["_applied_notice"] = "无可用贴图，已用安全材质"
            note(message + (" · " + request["_applied_notice"] if "_applied_notice" in request else ""))
            success = True
        except Exception as e:
            error = str(e)
            for kind, previous in ids.items():
                data = getattr(bpy.data,kind)
                for item in set(data)-previous:
                    if kind=="objects" or item.users==0:
                        data.remove(item)
            note(e)
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        finally:
            _task = None
            finish_receive(request, success, error)
        return {"FINISHED"}


def selection_state(obj, *, precise=True):
    faces = ""
    if obj and obj.type=="MESH" and obj.mode=="EDIT" and precise:
        import bmesh
        mesh_faces = bmesh.from_edit_mesh(obj.data).faces
        mesh_faces.index_update()
        indices = array("i", (f.index for f in mesh_faces if f.select))
        faces = hashlib.blake2s(indices, digest_size=16).hexdigest()
    return [obj.session_uid if obj else 0, obj.active_material_index if obj else 0,
            obj.mode if obj else "OBJECT", obj.data.session_uid if obj and obj.data else 0,
            obj.active_material.session_uid if obj and obj.active_material else 0, faces]


def target_state(ctx, *, material=False):
    state = selection_state(ctx.active_object)
    return state if material else state[:3] + state[-1:]


class ImportTargets:
    """Freeze the bound Blender target before a gallery worker starts resolving files."""
    def __init__(self, window, scene_uid):
        self.window = window
        windows = _session.setdefault("target_windows", {})
        live = list(bpy.context.window_manager.windows)
        for key in list(windows):
            if windows[key] not in live:
                del windows[key]
        self.window_id = next((key for key, value in windows.items() if value == window), None)
        if self.window_id is None:
            self.window_id = uuid.uuid4().hex
            windows[self.window_id] = window
        self.scene_uid = scene_uid
        self.lock = threading.Lock()
        self.closed = False
        self.serial = 0
        self.pending = None
        self.checked = OrderedDict()
        self.latest = self.snapshot(precise=True)

    def snapshot(self, *, precise):
        state = None
        if window_matches_scene(self.window, self.scene_uid):
            state = selection_state(self.window.view_layer.objects.active, precise=precise)
        return dict(document=_session["document"], window=self.window_id, scene=self.scene_uid, selection=state)

    def watch_selection(self):
        for key in ((bpy.types.LayerObjects, "active"), (bpy.types.Object, "active_material_index"),
                    (bpy.types.MaterialSlot, "material"), (bpy.types.Window, "scene")):
            bpy.msgbus.subscribe_rna(key=key, owner=self, args=(self,), notify=ImportTargets.update)

    def capture(self, *, selection):
        if threading.current_thread() is threading.main_thread():
            return self.snapshot(precise=selection)
        with self.lock:
            if self.closed:
                raise ValueError("窗口已关闭")
            if not selection:
                return self.latest
            if self.pending is None:
                self.serial += 1
                self.pending = (self.serial, self.latest)
            return dict(self.latest, sample=self.pending[0])

    def update(self):
        # Metadata, downloads and UI replies never wait for Blender's event loop.
        # Compare the submission snapshot with the first main-thread observation.
        current = self.snapshot(precise=False)
        with self.lock:
            pending, self.pending = self.pending, None
            state, old = current["selection"], self.latest["selection"]
            if state and state[2] == "EDIT":
                if pending or not old or state[:-1] != old[:-1]:
                    current = self.snapshot(precise=True)
                else:
                    current["selection"] = old
            if pending:
                serial, before = pending
                self.checked[serial] = current["selection"] if before == current else None
                if len(self.checked) > 256:
                    self.checked.popitem(last=False)
            self.latest = current

    def resolve(self, binding):
        if "sample" not in binding:
            return binding
        self.update()
        resolved = dict(binding)
        # An expired or ambiguous observation always requires explicit confirmation.
        resolved["selection"] = self.checked.get(resolved.pop("sample"))
        return resolved

    def close(self):
        with self.lock:
            self.closed = True
        bpy.msgbus.clear_by_owner(self)


def tick():
    global _task, _pool
    starting = None
    try:
        held=_session.setdefault("held",[])
        box=_session.get("box")
        if box:
            controller=_session["gallery"]
            controller.register_asset_libraries(asset_library.register)
            receive_texture_feedback(controller)
            process_closed = _session["proc"].poll() is not None
            if process_closed and not controller.settings["background"]:
                controller.claims.pause.set()
            switching = _session.get("cache_switch")
            stage_busy = _task and not _task.get("paths") and not _task["future"].done()
            change = None if switching or stage_busy else controller.take_idle_cache_change()
            for f in sorted(Path(box.name).glob("*.json"),key=lambda p:p.stat().st_mtime_ns):
                request = json.loads(f.read_text(encoding="utf-8-sig"))
                if binding := request.get("importTarget"):
                    request["importTarget"] = controller.targets.resolve(binding)
                if receipt := request.get("queueIntent"):
                    if not controller.import_pending(receipt):
                        f.unlink()
                        continue
                    request["_queue_controller"] = controller
                request["cache"] = str(controller.cache)
                held.append(request)
                f.unlink()
            held[:] = [request for request in held if receive_pending(request)]
            sync_project_state()
            if change:
                begin_cache_switch(controller, change)
            elif controller.cache_change and not switching and _session.get("cache_pending") != controller.cache_change[0]:
                _session["cache_pending"] = controller.cache_change[0]
                note("现有任务完成后自动切换下载库")
            elif process_closed and not switching and not controller.cache_change and not controller.busy():
                release_window()
        if _session.get("cache_switch"):
            advance_cache_switch(bpy.context)
        if _task and not receive_pending(_task["request"]):
            if _task["future"].done():
                _task = None
            return 0.1
        if not _task:
            if not held and not _session.get("proc"):
                if _session.get("cache_switch"):return .4
                if _pool:_pool.shutdown(wait=False);_pool=None
                return None
            if held:
                if not bpy.data.filepath:
                    if _session.get("message")!="请先保存 .blend；保存后将继续导入":note("请先保存 .blend；保存后将继续导入")
                    if not _session.get("proc") and _pool:_pool.shutdown(wait=False);_pool=None
                    return 0.5 if _session.get("proc") or _session.get("cache_switch") else None
                starting=held.pop(0)
                req=starting
                if not receive_pending(req):
                    return 0.1
                binding = req.get("importTarget")
                material = req.get("mode") == 1 and not req.get("action")
                with bpy.context.temp_override(**viewport(binding)):
                    state = binding["selection"] if binding and material else target_state(bpy.context, material=material)
                project = Path(bpy.data.filepath).parent
                if not _pool:_pool=ThreadPoolExecutor(max_workers=1)
                _task = dict(request=req, state=state, blend=bpy.data.filepath,
                     future=_pool.submit(project_assets.stage_request,Path(req["cache"]),project,req))
                note("正在收集所选文件到项目目录")
        elif not _task.get("paths") and _task["future"].done():
            _task["paths"] = _task["future"].result()
            req = _task["request"]
            with bpy.context.temp_override(**viewport(req.get("importTarget"))):
                if req.get("action") in {"textures","repair"} or _task["state"] == target_state(bpy.context, material=req.get("mode")==1):
                    bpy.ops.fabshelf.receive()
                else:
                    note("选择已改变。请在 Blender 的 Fab 面板确认导入目标。")
    except Exception as e:
        failed = _task["request"] if _task else starting
        _task = None
        if failed:
            finish_receive(failed, False, str(e))
        note(e)
    if _task and _task.get("paths") and not _session.get("proc") and not _session.get("cache_switch"):
        if _pool:_pool.shutdown(wait=False);_pool=None
        return None
    return 0.4


def submit_project_requests(context, requests):
    directory=project_assets.configured_directory()
    requests=[dict(req,project_directory=directory) for req in requests]
    after_runtime(context, lambda ctx: enqueue_project_requests(ctx, requests))


def enqueue_project_requests(context, requests):
    if not _session.get("gallery"):open_gallery(context)
    sync_project_state()
    controller=_session["gallery"]
    requests = [controller.project_request(dict(req, op="get")) for req in requests]
    def submit():
        errors=[]
        for req in requests:
            try:controller.handle(req)
            except Exception as e:errors.append(str(e))
        return errors
    try:
        future=controller.submit_cache_write(submit)
    except ValueError as exc:
        note(exc)
        return
    def complete():
        if controller.stop.is_set():return None
        if not future.done():return .3
        errors=future.result()
        if errors:note(" · ".join(errors))
        return None
    bpy.app.timers.register(complete,first_interval=.3)


def texture_selection(context):
    obj = context.active_object
    mat = obj.active_material if obj else None
    if not mat:
        return None
    return (bpy.data.filepath, context.scene.session_uid, obj.as_pointer(), mat.as_pointer(),
            obj.get("fab_target"), mat.get("fab_material_target"))


def texture_suggestion(context):
    switch = _session.get("texture_switch")
    if switch and switch["selection"] == texture_selection(context):
        return switch.get("result")


def receive_texture_feedback(controller):
    from queue import Empty
    feedback = getattr(controller, "texture_feedback", None)
    while feedback is not None:
        try:
            switch_id, result = feedback.get_nowait()
        except Empty:
            break
        switch = _session.get("texture_switch")
        if switch and switch["id"] == switch_id:
            switch["result"] = result
            if texture_suggestion(bpy.context):
                note(result["message"])


class FAB_OT_locate(bpy.types.Operator):
    bl_idname="fabshelf.locate"
    bl_label="在资产库中定位"
    reimport:bpy.props.BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self,context):
        obj = context.active_object
        src=project_assets.reference(obj.active_material if obj else None)
        if not src.get("uid"):return {"CANCELLED"}
        destination = dict(uid=src["uid"], title=src.get("title") or src["name"])
        if self.reimport:
            suggestion = texture_suggestion(context)
            if not suggestion or suggestion["uid"] != src["uid"]:
                self.report({"WARNING"}, "当前材质已改变，请重新选择贴图规格")
                return {"CANCELLED"}
            destination["reimport"] = suggestion
        def locate(ctx):
            open_gallery(ctx)
            from .catalog import atomic_json
            atomic_json(Path(_session["box"].name)/("out-"+os.urandom(8).hex()),dict(locate=destination))
        after_runtime(context, locate)
        return {"FINISHED"}


class FAB_OT_upgrade(bpy.types.Operator):
    bl_idname="fabshelf.upgrade_textures"
    bl_label="切换 Fab 贴图规格"
    resolution:bpy.props.EnumProperty(name="目标分辨率",items=[(str(k),f"{k}K","") for k in (1,2,4,8)],default="4")
    shared:bpy.props.BoolProperty(name="更新共用此材质的物体",default=False)
    check_online:bpy.props.BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    def invoke(self,context,event):
        return context.window_manager.invoke_props_dialog(self)

    def draw(self,context):
        self.layout.prop(self,"resolution")
        self.layout.prop(self,"shared")
        self.layout.label(text=project_text("仅替换兼容贴图，跨精度需另行导入", "Only compatible maps can be swapped"))
        if context.active_object and (mat := context.active_object.active_material):
            count=sum(any(s.material==mat for s in o.material_slots) for o in bpy.data.objects)
            self.layout.label(text=f"当前材质由 {count} 个物体使用")

    def execute(self,context):
        obj=context.active_object
        mat = obj.active_material if obj else None
        src = project_assets.texture_origin(obj, mat)
        if src.get("bridge"):
            self.report({"INFO"}, "请在副屏 Bridge 库中直接选择目标分辨率重新导入")
            return {"CANCELLED"}
        if not bpy.data.filepath or not src.get("uid"):
            self.report({"ERROR"},"请保存工程并选择带 Fab 来源的材质")
            return {"CANCELLED"}
        fmt = src.get("modelFormat") or src.get("fmt", "贴图")
        if fmt == "GLB":
            self.report({"INFO"}, "当前材质来自 GLB。请在详情选择对应规格文件包重新导入，原有材质保持不变")
            return {"CANCELLED"}
        try:
            k = int(self.resolution)
            bindings = project_assets.texture_bindings(obj, mat)
            _session.pop("texture_switch", None)
            if message := project_assets.upgrade_noop(bindings, k):
                note(message)
                self.report({"INFO"}, message)
                return {"FINISHED"}
            target = project_assets.capture_texture_target(obj, mat, bindings=bindings)
            target.update(switchId=uuid.uuid4().hex, checkOnline=self.check_online)
            _session["texture_switch"] = dict(id=target["switchId"], selection=texture_selection(context))
            request = dict(uid=src.get("uid", ""), source=src, k=k, fmt=fmt, action="textures",
                           target=target, shared=self.shared, **{"import": True})
            note(f"正在核对 {k}K 贴图与当前材质")
            submit_project_requests(context, [request])
        except (OSError, ValueError, RuntimeError) as e:
            self.report({"ERROR"},str(e))
            return {"CANCELLED"}
        return {"FINISHED"}


def apply_texture_upgrade(context, request, paths):
    target = request["target"]
    obj = context.scene.objects.get(target["name"])
    if not obj or obj.get("fab_target") != target["id"]:
        raise ValueError("原目标物体已更改，请重新选择")
    count = project_assets.upgrade(obj, paths, request)
    _session["import_directory"] = imported_directory(obj.active_material, paths)
    note(f"已更新 {count} 个贴图节点")
    return {"FINISHED"}


class FAB_RepairPackage(bpy.types.PropertyGroup):
    digest:bpy.props.StringProperty()
    label:bpy.props.StringProperty()
    online:bpy.props.BoolProperty()
    available:bpy.props.BoolProperty()
    selected:bpy.props.BoolProperty()


def project_text(chinese, english):
    controller=_session.get("gallery")
    settings=controller.settings if controller else _session.get("cache_switch",{}).get("previous_settings",{})
    return english if settings.get("language")=="en" else chinese


def imported_directory(material, paths):
    return project_assets.material_directory(material) or Path(paths[0]).parent


class FAB_OT_project_directory(bpy.types.Operator):
    bl_idname="fabshelf.project_directory"
    bl_label="设置工程素材目录 / Set Project Asset Folder"
    bl_options={"UNDO"}
    directory:bpy.props.StringProperty(subtype="DIR_PATH", options={"SKIP_SAVE"})
    follow_project:bpy.props.BoolProperty(options={"HIDDEN","SKIP_SAVE"})

    def invoke(self,context,event):
        if self.follow_project:
            return self.execute(context)
        self.directory=project_assets.configured_directory() or (
            str(Path(bpy.data.filepath).parent) if bpy.data.filepath else str(Path.home())
        )
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self,context):
        if not self.follow_project and not self.directory.strip():
            self.report({"ERROR"},project_text("请选择工程素材目录","Choose a project asset folder"))
            return {"CANCELLED"}
        try:
            project_assets.set_directory("" if self.follow_project else self.directory)
            sync_project_state()
        except (OSError,ValueError,RuntimeError) as error:
            self.report({"ERROR"},str(error))
            return {"CANCELLED"}
        self.report({"INFO"},project_text("新解包的素材将使用此目录","Newly extracted assets will use this folder"))
        return {"FINISHED"}


class FAB_OT_relocate_textures(bpy.types.Operator):
    bl_idname="fabshelf.relocate_textures"
    bl_label="重新定位素材目录 / Relocate Asset Folder"
    bl_options={"UNDO"}
    directory:bpy.props.StringProperty(subtype="DIR_PATH")

    def invoke(self,context,event):
        self.directory=project_assets.configured_directory() or (
            str(Path(bpy.data.filepath).parent) if bpy.data.filepath else ""
        )
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self,context):
        if not bpy.data.filepath:
            self.report({"WARNING"},project_text("请先保存工程","Save the project first"))
            return {"CANCELLED"}
        try:
            count,failures=project_assets.relocate(Path(prefs(context).cache),self.directory)
        except (OSError,ValueError,RuntimeError) as error:
            self.report({"ERROR"},str(error))
            return {"CANCELLED"}
        summary=project_text(f"已重定位 {count} 张贴图，仍待修复 {len(failures)} 张",
                             f"Relocated {count} textures. {len(failures)} still need repair.")
        self.report({"INFO" if not failures else "WARNING"},summary)
        if failures:
            self.report({"WARNING"}," · ".join(failures[:5]))
        return {"FINISHED"}


class FAB_OT_repair(bpy.types.Operator):
    bl_idname="fabshelf.repair_textures"
    bl_label="检查并修复 Fab 贴图"
    packages:bpy.props.CollectionProperty(type=FAB_RepairPackage)

    def invoke(self,context,event):
        if not bpy.data.filepath:
            self.report({"WARNING"},"请先保存工程")
            return {"CANCELLED"}
        cache=Path(prefs(context).cache)
        self.packages.clear()
        checked = {}
        for img,src,member in project_assets.missing_images(cache):
            row=self.packages.add()
            row.digest=src["hash"]
            row.name=img.name
            if src.get("bridge"):
                try:
                    if project_assets.project_copy(src, member, image=img, cache=cache):
                        row.available = row.selected = True
                        row.label = img.name + " · 本地可修复"
                        continue
                    bridge.source_files(cache, src, [member])
                except (OSError, ValueError, KeyError) as error:
                    row.label = img.name + " · " + str(error)
                else:
                    row.available = row.selected = True
                    row.label = img.name + " · Bridge 源文件可修复"
                continue
            row.online=not (project_assets.project_copy(src,member,image=img,cache=cache)
                            or project_assets.has_package(cache,src,checked))
            row.available=not row.online or bool(src.get("uid") and src.get("file"))
            row.selected=not row.online
            size=src.get("bytes",0)
            route=(f"下载整包 {size/1048576:.1f} MiB" if size else "下载整包 · 大小未知") if row.available else "缺少来源"
            row.label=img.name+" · "+(route if row.online else "本地可修复")
        if not self.packages:
            self.report({"INFO"},"未发现缺失或损坏的 Fab 贴图")
            return {"FINISHED"}
        return context.window_manager.invoke_props_dialog(self,width=540)

    def draw(self,context):
        row=self.layout.row()
        row.operator_context="INVOKE_DEFAULT"
        row.operator("fabshelf.relocate_textures",text=project_text("重新定位素材目录","Relocate asset folder"),icon="FILE_FOLDER")
        for item in self.packages:
            row=self.layout.row()
            row.enabled=item.available
            row.prop(item,"selected",text=item.label)

    def execute(self,context):
        cache=Path(prefs(context).cache)
        selected={item.name for item in self.packages if item.selected and item.available}
        pending={}
        checked = {}
        for img,src,member in list(project_assets.missing_images(cache)):
            if img.name not in selected:continue
            if src.get("bridge"):continue
            if (project_assets.project_copy(src,member,image=img,cache=cache)
                    or project_assets.has_package(cache,src,checked)):continue
            req=pending.setdefault(src["hash"],dict(uid=src["uid"],source=src,file=src["file"],k=src.get("k",0),action="repair",files=[],target=[],**{"import":True}))
            if member not in req["files"]:req["files"].append(member)
            req["target"].append(img.name)
            req.setdefault("repair_targets",{})[img.name]=[member,bpy.path.abspath(img.filepath)]
        count,failures=project_assets.relink(cache,selected)
        if pending:submit_project_requests(context,list(pending.values()))
        self.report({"INFO"},f"已修复 {count} 张贴图，已提交 {len(pending)} 个下载包")
        if failures:self.report({"WARNING"}," · ".join(failures))
        return {"FINISHED"}


class FAB_PT_panel(bpy.types.Panel):
    bl_label = "Fab in Blender"
    bl_idname = "FAB_PT_shelf"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Fab"

    def draw(self, context):
        col = self.layout.column()
        col.operator("fabshelf.open", icon="WINDOW")
        draw_download_library(col, context)
        custom = bool(project_assets.configured_directory())
        project_folder = project_import_directory()
        project=col.box()
        project.label(text=project_text("导入素材位置 · 当前工程", "Import folder · This project"))
        modes = project.row(align=True)
        modes.operator("fabshelf.project_directory", text=project_text("随工程", "Alongside project"),
                       depress=not custom).follow_project = True
        modes.operator("fabshelf.project_directory", text=project_text("自定义文件夹", "Custom folder"),
                       depress=custom, icon="FILEBROWSER").follow_project = False
        if project_folder:
            draw_folder_path(project, context, project_folder)
            if not bpy.data.filepath:
                project.label(text=project_text("保存工程后导入此目录", "Save the project to import here"))
            project.operator("fabshelf.open_storage_folder", text=project_text("打开工程素材目录", "Open import folder"),
                             icon="FILE_FOLDER").project = True
        else:
            project.label(text=project_text("保存工程后使用 Assets/Fab","Save the project to use Assets/Fab"))
        if directory:=_session.get("import_directory"):
            col.operator("wm.path_open",text=project_text("打开上次导入的文件夹","Open last imported asset folder"),
                         icon="FILE_FOLDER").filepath=str(directory)
        if _session.get("runtime_error"):
            col.operator("wm.url_open",text="微软 WebView2 离线安装包").url="https://developer.microsoft.com/microsoft-edge/webview2/#download"
        col.operator("fabshelf.repair_textures",icon="IMAGE_DATA")
        obj=context.active_object
        material=obj.active_material if obj else None
        src=project_assets.reference(material)
        if src.get("hash"):
            box=col.box()
            box.label(text=("Bridge 来源 · " if src.get("bridge") else "Fab 来源 · ")+(src.get("title") or src["name"]))
            origin = project_assets.texture_origin(obj, material)
            if model := origin.get("modelMember"):
                box.label(text=project_text("原始模型", "Original model") + " · " + Path(model).name)
            if recipe_summary := project_assets.material_recipe_summary(material):
                box.label(text=project_text("导入配方", "Import recipe") + " · " + project_text(*recipe_summary))
            if src.get("bridge"):
                box.label(text=project_text("换档请在副屏 Bridge 库重新导入", "Choose another resolution in the Bridge library"))
            elif src.get("uid") and (origin.get("modelFormat") or origin.get("fmt")) != "GLB":
                box.operator("fabshelf.upgrade_textures")
                if (hint := texture_suggestion(context)) and hint["uid"] == src["uid"]:
                    k = hint["textureK"]
                    box.label(text=f"{hint['previous']} → {hint['label']} · {k}K", icon="INFO")
                    box.label(text=project_text("模型精度不同，原材质未改动", "Different mesh tier. Material unchanged"))
                    box.operator("fabshelf.locate", text=project_text("查看整包并重新导入", "Review package for reimport"),
                                 icon="VIEWZOOM").reimport = True
                    if hint["canCheck"]:
                        check = box.operator("fabshelf.upgrade_textures",
                                             text=project_text("联网查找同精度贴图", "Check online for compatible maps"))
                        check.check_online = True
                        check.resolution = str(k)
            if src.get("uid"):
                box.operator("fabshelf.locate",icon="VIEWZOOM")
            folder=project_assets.material_directory(material)
            if folder is None and project_folder:
                folder=project_folder/src["hash"]
            if folder:
                box.operator("wm.path_open",text=project_text("打开项目资产目录","Open project asset folder"),
                             icon="FILE_FOLDER").filepath=str(folder)
        if _session.get("message"):
            draw_folder_path(col, context, _session["message"])
        if _task and _task.get("paths"):
            col.operator("fabshelf.receive", text="向当前目标导入")


classes = (FAB_Preferences,FAB_OT_choose_download_library,FAB_OT_open_storage_folder,FAB_OT_import,FAB_OT_open,FAB_OT_locate,FAB_OT_upgrade,
           FAB_RepairPackage,FAB_OT_project_directory,FAB_OT_relocate_textures,FAB_OT_repair,FAB_PT_panel)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)

    bpy.app.handlers.load_pre.append(close_session)
    bpy.app.handlers.save_post.append(resume_saved)


def unregister():
    if bpy.app.timers.is_registered(tick):
        bpy.app.timers.unregister(tick)
    close_session()
    bpy.app.handlers.load_pre.remove(close_session)
    bpy.app.handlers.save_post.remove(resume_saved)

    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


















