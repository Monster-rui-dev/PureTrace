"""
净痕 Studio · PureTrace 独立桌面客户端启动器。

优先使用 PyWebView（Windows 原生 WebView2）创建无边框自定义标题栏的原生桌面窗口，
窗口生命周期与本地 127.0.0.1 离线服务严格绑定，关闭即退出，不再受浏览器节流影响。
若极少数旧系统未安装 WebView2，则自动回退到本机 Edge / Chrome 应用窗口或默认浏览器。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
if getattr(sys, "frozen", False):
    HERE = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from deaitrace import __app_name__, __app_en__, webapp


def _find_icon() -> str | None:
    cands = [
        os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "icon.ico"),
        os.path.join(HERE, "icon.ico"),
    ]
    for p in cands:
        if p and os.path.isfile(p):
            return p
    return None


def _find_chromium_app() -> str | None:
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
    ]
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return None


def _profile_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = os.path.join(base, "PureTrace", "app_profile")
    os.makedirs(d, exist_ok=True)
    return d


def _launch_browser_fallback(url: str):
    browser = _find_chromium_app()
    if browser:
        args = [
            browser,
            f"--app={url}",
            f"--user-data-dir={_profile_dir()}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=Translate,CalculateNativeWinOcclusion",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--window-size=1360,860",
        ]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        try:
            subprocess.Popen(args, creationflags=creationflags)
            return
        except OSError:
            pass
    webbrowser.open(url)


class _DesktopBridge:
    """暴露给前端的原生桌面窗口控制与系统对话框桥接。"""

    def __init__(self):
        self._window = None
        self._maximized = False

    def bind(self, window):
        self._window = window

    def get_shell_info(self) -> dict:
        return {
            "desktop": True,
            "frameless": True,
            "maximized": self._maximized,
        }

    def minimize(self) -> bool:
        if self._window is None:
            return False
        self._window.minimize()
        return True

    def toggle_maximize(self) -> bool:
        if self._window is None:
            return False
        if self._maximized:
            self._window.restore()
            self._maximized = False
        else:
            self._window.maximize()
            self._maximized = True
        return self._maximized

    def close(self) -> bool:
        if self._window is None:
            return False
        self._window.destroy()
        return True

    def pick_folder(self, initial: str = "") -> str:
        if self._window is None:
            return ""
        import webview

        dlg_type = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
        if dlg_type is None:
            dlg_type = getattr(webview, "FOLDER_DIALOG", 20)
        directory = initial if initial and os.path.isdir(initial) else ""
        res = self._window.create_file_dialog(dlg_type, directory=directory)
        if res and len(res) > 0:
            return str(res[0])
        return ""

    def pick_file(self, initial: str = "") -> str:
        if self._window is None:
            return ""
        import webview

        dlg_type = getattr(getattr(webview, "FileDialog", None), "OPEN", None)
        if dlg_type is None:
            dlg_type = getattr(webview, "OPEN_DIALOG", 10)
        directory = initial if initial and os.path.isdir(initial) else ""
        res = self._window.create_file_dialog(dlg_type, directory=directory)
        if res and len(res) > 0:
            return str(res[0])
        return ""


def _is_file_locked(path: str) -> bool:
    if not os.path.exists(path):
        return False
    try:
        os.rename(path, path)
        return False
    except OSError:
        return True


def _acquire_profile_dir() -> tuple[str, object | None, bool]:
    """返回 (storage_path, lock_file_handle, is_temp)。

    若默认配置目录已被另一个正在运行的净痕 Studio（含旧版）占用，
    自动回退到独立临时目录，避免 WebView2 报 0x800700AA 黑屏。
    """
    primary = _profile_dir()
    wv_locks = (
        os.path.join(primary, "EBWebView", "lockfile"),
        os.path.join(primary, "lockfile"),
        os.path.join(primary, "EBWebView", "Default", "LOCK"),
    )
    if any(_is_file_locked(p) for p in wv_locks):
        return tempfile.mkdtemp(prefix="puretrace_wv2_"), None, True
    lock_path = os.path.join(primary, ".instance.lock")
    fh = None
    if sys.platform == "win32":
        try:
            import msvcrt
            fh = open(lock_path, "a+b")
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return primary, fh, False
        except OSError:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
            return tempfile.mkdtemp(prefix="puretrace_wv2_"), None, True
    return primary, None, False


def _release_profile_dir(storage: str, fh: object | None, is_temp: bool):
    if fh is not None:
        try:
            if sys.platform == "win32":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        try:
            fh.close()
        except OSError:
            pass
    if is_temp and storage and os.path.isdir(storage):
        shutil.rmtree(storage, ignore_errors=True)


def _run_pywebview(url: str) -> bool:
    try:
        import webview
    except Exception:
        return False

    bridge = _DesktopBridge()
    title = f"{__app_name__} · {__app_en__}"
    storage, lock_fh, is_temp = _acquire_profile_dir()
    try:
        win = webview.create_window(
            title=title,
            url=url,
            js_api=bridge,
            width=1360,
            height=860,
            min_size=(1060, 680),
            resizable=True,
            frameless=True,
            easy_drag=False,
            background_color="#090b0f",
            text_select=True,
        )
        bridge.bind(win)
        icon_path = _find_icon()
        start_kwargs = {
            "debug": False,
            "private_mode": False,
            "storage_path": storage,
        }
        if sys.platform == "win32":
            start_kwargs["gui"] = "edgechromium"
        if icon_path:
            try:
                webview.start(icon=icon_path, **start_kwargs)
                return True
            except TypeError:
                pass
        webview.start(**start_kwargs)
        return True
    except Exception:
        return False
    finally:
        _release_profile_dir(storage, lock_fh, is_temp)


def main():
    serve_only = "--serve-only" in sys.argv
    browser_only = "--browser" in sys.argv
    port = 0
    if "--port" in sys.argv:
        idx = sys.argv.index("--port")
        if idx + 1 < len(sys.argv):
            port = int(sys.argv[idx + 1])
    initial_tab = ""
    if "--tab" in sys.argv:
        idx = sys.argv.index("--tab")
        if idx + 1 < len(sys.argv):
            initial_tab = sys.argv[idx + 1].strip().lstrip("#")

    if serve_only:
        httpd, url, _state = webapp.start_server(port=port, auto_shutdown=False)
        if sys.stdout:
            print(f"{__app_name__} Web UI running at {url}", flush=True)
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            pass
        httpd.shutdown()
        httpd.server_close()
        return

    if not browser_only:
        httpd, url, _state = webapp.start_server(port=port, auto_shutdown=False)
        launch_url = f"{url}#{initial_tab}" if initial_tab else url
        ok = _run_pywebview(launch_url)
        httpd.shutdown()
        httpd.server_close()
        if ok:
            return

    httpd, url, state = webapp.start_server(port=port, auto_shutdown=True)
    launch_url = f"{url}#{initial_tab}" if initial_tab else url
    _launch_browser_fallback(launch_url)
    try:
        while not state.should_exit():
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    httpd.shutdown()
    httpd.server_close()


if __name__ == "__main__":
    main()
