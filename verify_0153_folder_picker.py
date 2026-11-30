"""Drive the real storage preference and its native Windows pickers with disposable paths."""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from zipfile import ZipFile

import bpy

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))


SCRIPT = """
(async () => {
  const check = (ok, message) => {if (!ok) throw Error(message)};
  const step = stage => rpc("qaFolderStep", {stage});
  try {
    await openPreferences("存储");
    const input = document.querySelector("#libraryDir");
    const browse = document.querySelector("#chooseLibraryDir");
    const original = prefState.cache;
    input.value = original + "/unsaved-manual-draft";
    const draft = input.value;
    await step("cancel");
    await browse.onclick();
    check(input.value === draft && prefState.cache === original, "Cancelling lost the draft");
    await step("accept-original");
    await browse.onclick();
    check(input.value === original, "Native picker did not return the initial active folder");
    input.value = NEW_FOLDER;
    await step("accept-new");
    await browse.onclick();
    check(input.value === NEW_FOLDER && prefState.cache === original && !prefState.nextCache,
          "Selecting changed the effective cache before Save");
    await step("cancel-file");
    check((await rpc("materialChoice", {choice:"localFile",path:"unselected"})) === false,
          "Cancelling file selection closed the material decision");
    await step("accept-file");
    check((await rpc("materialChoice", {choice:"localFile",path:"unselected"})) === TEST_IMAGE,
          "Native file picker returned the wrong path");
    await document.querySelector("#prefSave").onclick();
    check(prefState.nextCache === NEW_FOLDER && input.disabled && browse.disabled,
          "Save did not retain the effective path and expose the pending switch");
    await rpc("qaFolderResult", {ok:true});
  } catch (e) {await rpc("qaFolderResult", {error:String(e)})}
})();
"""


def native_dialog(process):
    user = ctypes.windll.user32
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    found = []

    @callback
    def window(hwnd, unused):
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == process.pid and user.IsWindowVisible(hwnd):
            name = ctypes.create_unicode_buffer(64)
            user.GetClassNameW(hwnd, name, len(name))
            if name.value == "#32770":
                found.append(hwnd)
        return True

    user.EnumWindows(window, 0)
    return found[0] if found else None


def file_name_edit(dialog):
    user = ctypes.windll.user32
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.GetParent.argtypes = (wintypes.HWND,)
    user.GetParent.restype = wintypes.HWND
    edits = []

    @callback
    def child(hwnd, unused):
        name = ctypes.create_unicode_buffer(64)
        user.GetClassNameW(hwnd, name, len(name))
        if name.value == "Edit":
            ids = []
            parent = hwnd
            while parent and parent != dialog:
                ids.append(user.GetDlgCtrlID(parent))
                parent = user.GetParent(parent)
            edits.append((hwnd, ids))
        return True

    user.EnumChildWindows(dialog, child, 0)
    candidate = next((hwnd for hwnd, ids in edits if 1148 in ids or 1152 in ids), None)
    assert candidate, ("Test dialog has no file name edit", edits)
    return candidate


def run(root, package):
    host, box, cache = (root / name for name in ("host", "ipc", "active"))
    new = root / "新共享库"
    image = root / "材质.png"
    runtime = REPO / "fab_shelf/runtime"
    if package:
        addons = root / "scripts/addons"
        with ZipFile(package) as archive:
            archive.extractall(addons)
        sys.path.insert(0, str(addons))
        runtime = addons / "fab_shelf/runtime"
    from fab_shelf import gallery
    from verify_012 import png_bytes
    image.write_bytes(png_bytes())
    for directory in (box, cache, new):
        directory.mkdir()
    libraries = ("Gallery091.exe", "WebView2Loader.dll", "Microsoft.Web.WebView2.Core.dll",
                 "Microsoft.Web.WebView2.WinForms.dll")
    files = [*libraries, *(f"gallery/{p.name}" for p in (runtime / "gallery").iterdir())]
    (host / "gallery").mkdir(parents=True)
    for name in files:
        shutil.copyfile(runtime / name, host / name)
    index = host / "gallery/index.html"
    index.write_text(index.read_text(encoding="utf8").replace("</body>", '<script src="test.js"></script></body>'),
                     encoding="utf8")
    script = SCRIPT.replace("NEW_FOLDER", json.dumps(str(new))).replace("TEST_IMAGE", json.dumps(str(image)))
    (host / "gallery/test.js").write_text(script, encoding="utf8")
    ctl = gallery.Gallery(cache, box)
    original_handle = ctl.handle
    received, closed, result = [], [], {}

    def commands(query):
        if query["op"] == "qaFolderStep":
            received.append(query["stage"])
            return True
        if query["op"] == "qaFolderResult":
            result.update(query)
            return True
        if query["op"] == "materialChoice" and received[-1:] == ["accept-file"] and query.get("path") == str(image):
            return query["path"]
        if query["op"] in ("materialChoice", "chooseDownloadFolder"):
            result["error"] = "Unconfirmed native choice reached the backend"
            return False
        return original_handle(query)

    def offline(*args, **kwargs):
        raise ValueError("Offline test")

    ctl.handle, ctl.api = commands, offline
    proc = None
    try:
        proc = subprocess.Popen([str(host / "Gallery091.exe"), str(box), str(os.getpid()), str(cache),
                                 "Folder picker test", str(root / "profile")])
        deadline = time.monotonic() + 40
        user = ctypes.windll.user32
        user.GetDlgItem.argtypes = (wintypes.HWND, ctypes.c_int)
        user.GetDlgItem.restype = wintypes.HWND
        user.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user.SendMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPCWSTR)
        while not result and time.monotonic() < deadline and proc.poll() is None:
            if len(received) > len(closed) and (dialog := native_dialog(proc)):
                stage = received[len(closed)]
                button = user.GetDlgItem(dialog, 2 if stage.startswith("cancel") else 1)
                if stage == "accept-file":
                    assert user.SendMessageW(file_name_edit(dialog), 0x000C, 0, str(image))  # WM_SETTEXT
                if button and user.IsWindowEnabled(button):
                    assert user.PostMessageW(button, 0x00F5, 0, 0)  # BM_CLICK on this process's dialog
                    closed.append(stage)
            time.sleep(.035)
        assert result.get("ok"), (result, received, closed)
        assert closed == ["cancel", "accept-original", "accept-new", "cancel-file", "accept-file"]
        assert ctl.cache == cache and ctl.cache_change[0] == new
        print("FOLDER_PICKER_PASS", "real WebView2", closed, flush=True)
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
            proc.wait(8)
        ctl.close()
        ctl.join()


def blender_pickers(root):
    """Exercise the same operators as the two N-panel sections, including native modal cancellation."""
    import addon_utils
    import traceback

    assert not bpy.app.background and not bpy.data.filepath
    assert Path(os.environ["BLENDER_USER_CONFIG"]) == root / "config"
    bpy.context.preferences.filepaths.temporary_directory = str(root / "temp")
    if (root / "scripts/addons").is_dir():
        sys.path.insert(0, str(root / "scripts/addons"))
    addon = addon_utils.enable("fab_shelf", default_set=True)
    original, chosen = [root / name for name in ("shared", "自选文件夹")]
    for directory in (original, chosen):
        directory.mkdir()
    addon.prefs(bpy.context).cache = str(original)
    window = bpy.context.window_manager.windows[0]
    view = next(area for area in window.screen.areas if area.type == "VIEW_3D")
    view.spaces.active.show_region_ui = True
    view_region = next(region for region in view.regions if region.type == "WINDOW")

    def select(operator, *, accept):
        with bpy.context.temp_override(window=window, area=view, region=view_region):
            assert operator("INVOKE_DEFAULT") == {"RUNNING_MODAL"}
        while True:
            browser = next(((w, a) for w in bpy.context.window_manager.windows for a in w.screen.areas
                            if a.type == "FILE_BROWSER" and a.spaces.active.params), None)
            if browser:
                break
            yield
        picker, area = browser
        region = next(region for region in area.regions if region.type == "WINDOW")
        with bpy.context.temp_override(window=picker, area=area, region=region):
            if accept:
                area.spaces.active.params.directory = os.fsencode(str(chosen) + os.sep)
                assert bpy.ops.file.execute() == {"FINISHED"}
            else:
                assert bpy.ops.file.cancel() == {"FINISHED"}
        yield

    def cases():
        with bpy.context.temp_override(window=window, area=view, region=view_region):
            sidebar = next(region for region in view.regions if region.type == "UI")
            if hasattr(sidebar, "active_panel_category"):
                sidebar.active_panel_category = "Fab"
        yield
        yield from select(bpy.ops.fabshelf.choose_download_library, accept=False)
        assert addon.download_directory(bpy.context) == original
        yield from select(bpy.ops.fabshelf.choose_download_library, accept=True)
        assert addon.download_directory(bpy.context) == chosen
        yield from select(bpy.ops.fabshelf.project_directory, accept=False)
        assert addon.project_import_directory() is None
        yield from select(bpy.ops.fabshelf.project_directory, accept=True)
        assert addon.project_import_directory() == chosen
        assert bpy.ops.fabshelf.project_directory(follow_project=True) == {"FINISHED"}
        assert addon.project_import_directory() is None and addon.download_directory(bpy.context) == chosen

    steps = cases()
    deadline = time.monotonic() + 28

    def tick():
        try:
            assert time.monotonic() < deadline, "Blender file selector timed out"
            next(steps)
            return .2
        except StopIteration:
            print("BLENDER_PICKERS_PASS", bpy.app.version_string, "global and per-project cancel/apply", flush=True)
            bpy.ops.wm.quit_blender()
        except Exception:
            traceback.print_exc()
            sys.stderr.flush()
            os._exit(1)

    bpy.app.timers.register(tick, first_interval=.4)


if __name__ == "__main__":
    args = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    if args and args[0] == "--picker-child":
        blender_pickers(Path(args[1]))
    else:
        with tempfile.TemporaryDirectory(dir=REPO.parent, prefix="qa-folders-", ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            run(root, next((arg for arg in args if not arg.startswith("--")), None))
            if "--blender-ui" in args:
                (root / "config").mkdir()
                (root / "temp").mkdir()
                env = dict(os.environ, BLENDER_USER_CONFIG=str(root / "config"),
                           BLENDER_USER_SCRIPTS=str(root / "scripts"), TEMP=str(root / "temp"), TMP=str(root / "temp"))
                subprocess.run([bpy.app.binary_path, "--factory-startup", "--disable-autoexec", "-noaudio",
                                "--window-geometry", "100", "100", "880", "660", "--python-exit-code", "1",
                                "--python", str(Path(__file__).resolve()), "--", "--picker-child", str(root)],
                               check=True, timeout=45, env=env)
