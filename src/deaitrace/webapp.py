"""
本地 Web UI 服务（纯标准库 http.server，100% 离线，仅监听 127.0.0.1）。

提供 REST API 给前端单页应用（static/index.html），并内置心跳退出机制：
浏览器窗口关闭后自动退出后台进程，不留僵尸进程。
"""

from __future__ import annotations

import base64
import binascii
import difflib
import hmac
import json
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from html import unescape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import (
    __app_en__,
    __app_name__,
    __author__,
    __version__,
    avops,
    codeops,
    custom,
    licensing,
    llmops,
    mediaops,
    score,
    textops,
    unlocker,
)

mimetypes.add_type("image/avif", ".avif")
mimetypes.add_type("image/webp", ".webp")

MAX_UPLOAD_BYTES = 120 * 1024 * 1024

HEARTBEAT_IDLE_TIMEOUT = 300.0
NO_CLIENT_TIMEOUT = 120.0

TEXT_EXT = {".txt", ".md", ".csv", ".text"}
IMG_EXT = set(mediaops.IMG_EXTS)
DOC_EXT = {".docx", ".pptx", ".xlsx", ".pdf"}
AV_EXT = set(avops.AV_EXT)
CODE_EXT = codeops.CODE_EXT


def resource_dir() -> str:
    """静态资源与示例所在目录（兼容源码运行、PyInstaller 与 Nuitka 编译）。"""
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        meipass = getattr(
            sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable))
        )
        if os.path.isdir(os.path.join(meipass, "static")):
            return meipass
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def desktop_dir() -> str:
    home = os.path.expanduser("~")
    for cand in (
        os.path.join(home, "Desktop"),
        os.path.join(home, "OneDrive", "Desktop"),
    ):
        if os.path.isdir(cand):
            return cand
    return home


def _writable_dir(path: str) -> bool:
    """能不能往这个目录里写文件（存在就建、写个探针再删）。"""
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".deaitrace_write_test")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False


def output_dir() -> str:
    """清理结果存放目录：用户选过就用他的，没选过就放桌面。

    永不覆盖原文件；目录不可写时自动退回桌面。
    """
    chosen = str(custom.load_settings().get("output_dir") or "").strip()
    if chosen:
        chosen = os.path.expandvars(os.path.expanduser(chosen))
        if _writable_dir(chosen):
            return chosen
    desk = desktop_dir()
    try:
        os.makedirs(desk, exist_ok=True)
    except OSError:
        pass
    return desk


def set_output_dir(path: str) -> tuple[bool, str]:
    """记下新的保存位置，返回 (是否成功, 实际生效的目录)。"""
    raw = (path or "").strip().strip('"').strip()
    if not raw:
        return False, output_dir()
    low = raw.lower()
    if low in ("桌面", "desktop", "~desktop"):
        raw = desktop_dir()
    elif low in ("文档", "documents", "我的文档"):
        raw = os.path.join(os.path.expanduser("~"), "Documents")
    path = os.path.abspath(os.path.expandvars(os.path.expanduser(raw)))
    if not _writable_dir(path):
        return False, output_dir()
    data = custom.load_settings()
    data["output_dir"] = path
    custom.save_settings(data)
    return True, path


def _pick_folder_native(initial: str) -> str:
    """弹 Windows 原生「选择文件夹」对话框，返回选中的路径（取消返回空）。"""
    if sys.platform != "win32":
        return ""
    tmp = os.path.join(tempfile.gettempdir(), "deai_pick_%s.txt" % uuid.uuid4().hex)
    init = (initial or desktop_dir()).replace("'", "''")
    tmp_s = tmp.replace("'", "''")
    ps = f"""
Add-Type -AssemblyName System.Windows.Forms | Out-Null
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.FormBorderStyle = 'None'
$owner.StartPosition = 'CenterScreen'
$owner.Size = New-Object System.Drawing.Size(1,1)
$owner.Opacity = 0
$owner.Show()
$dlg = New-Object System.Windows.Forms.FolderBrowserDialog
$dlg.Description = '选一个文件夹：以后清理好的文件都存这里'
$dlg.ShowNewFolderButton = $true
$dlg.SelectedPath = '{init!s}'
if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {{
  [IO.File]::WriteAllText('{tmp_s!s}', $dlg.SelectedPath, (New-Object System.Text.UTF8Encoding($false)))
}}
$owner.Close()
"""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-WindowStyle", "Hidden", "-Command", ps],
            creationflags=flags,
            timeout=300,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return ""
    out = ""
    if os.path.isfile(tmp):
        try:
            with open(tmp, "r", encoding="utf-8-sig") as f:
                out = f.read().strip()
        except OSError:
            out = ""
        try:
            os.remove(tmp)
        except OSError:
            pass
    return out


def allowed_roots() -> list[str]:
    """预览 / 打开本地网页时允许访问的目录（只读）。"""
    roots = [output_dir(), desktop_dir()]
    docs = os.path.join(os.path.expanduser("~"), "Documents")
    if os.path.isdir(docs):
        roots.append(docs)
    return [os.path.abspath(r) for r in roots]


def is_allowed(path: str) -> bool:
    p = os.path.normcase(os.path.abspath(path))
    for root in allowed_roots():
        r = os.path.normcase(os.path.abspath(root))
        if p == r or p.startswith(r + os.sep):
            return True
    return False


def recent_pages(limit: int = 40) -> list[dict]:
    """桌面（含一层子目录）、我的文档与 output 里最近的网页，供「最近网页」下拉。"""
    desk = desktop_dir()
    folders = [desk, output_dir()]
    docs = os.path.join(os.path.expanduser("~"), "Documents")
    if os.path.isdir(docs):
        folders.append(docs)
    try:
        for entry in os.scandir(desk):
            if entry.is_dir() and not entry.name.startswith((".", "$")):
                folders.append(entry.path)
                if len(folders) > 160:
                    break
    except OSError:
        pass

    seen, out = set(), []
    for folder in folders:
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for e in entries:
            try:
                if not e.is_file():
                    continue
                if os.path.splitext(e.name)[1].lower() not in (".html", ".htm"):
                    continue
                st = e.stat()
                if st.st_size > MAX_UPLOAD_BYTES or e.path in seen:
                    continue
                seen.add(e.path)
                out.append({
                    "path": e.path,
                    "name": e.name,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                })
            except OSError:
                continue
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out[:limit]


def recent_outputs(limit: int = 12) -> list[dict]:
    """output 目录里最近生成的结果文件，最新在前。"""
    out = []
    try:
        entries = list(os.scandir(output_dir()))
    except OSError:
        return out
    for e in entries:
        try:
            if not e.is_file() or e.name.startswith("."):
                continue
            st = e.stat()
            out.append({
                "path": e.path,
                "name": e.name,
                "size": st.st_size,
                "mtime": st.st_mtime,
            })
        except OSError:
            continue
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out[:limit]


_PARA_END = re.compile(r"</w:p>|</a:p>", re.I)
_TAG = re.compile(r"<[^>]+>")


def _xml_to_text(xml: str) -> str:
    """把 Word / PowerPoint 的 XML 粗略还原成可读段落。"""
    xml = xml.replace("<w:tab/>", "\t").replace("<w:br/>", "\n")
    xml = _PARA_END.sub("\n", xml)
    txt = unescape(_TAG.sub("", xml))
    lines = [ln.strip() for ln in txt.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def extract_doc_text(path: str, limit: int = 6000) -> tuple[str, str]:
    """从清理后的 docx / pptx / xlsx 里抽正文，供界面里直接看内容。"""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        return "", "PDF 是二进制版式文件，这里不做文本预览；点「打开文档」直接看原样"
    if ext not in (".docx", ".pptx", ".xlsx"):
        return "", "该格式不做文本预览"
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            if ext == ".docx":
                if "word/document.xml" not in names:
                    return "", "文档里没有正文（缺 document.xml）"
                text = _xml_to_text(
                    z.read("word/document.xml").decode("utf-8", "replace")
                )
            elif ext == ".pptx":
                slides = sorted(
                    (n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                    key=lambda n: int(re.findall(r"\d+", n)[-1]),
                )
                chunks = []
                for n in slides:
                    t = _xml_to_text(z.read(n).decode("utf-8", "replace"))
                    if t:
                        chunks.append(t)
                text = "\n\n".join(chunks)
            else:
                text = ""
                if "xl/sharedStrings.xml" in names:
                    text = _xml_to_text(
                        z.read("xl/sharedStrings.xml").decode("utf-8", "replace")
                    )
    except Exception as e:
        return "", "读取失败：%s" % e

    total = len(text)
    if not text.strip():
        return "", "正文为空，或这个文件里没有可抽取的文字"
    note = "共 %d 字" % total
    if total > limit:
        text = text[:limit]
        note += "，预览前 %d 字" % limit
    return text, note


PREVIEW_DIR = os.path.join(tempfile.gettempdir(), "deaitrace_preview")
PREVIEW_MAP: dict[str, str] = {}
PREVIEW_LOCK = threading.Lock()


def _inject_base(html: str, base_dir: str) -> str:
    """预览页注入 <base>，让 images/xx.jpg 这类相对路径落到 /fs/ 上（仅允许受控目录）。"""
    if not base_dir or not is_allowed(base_dir):
        return html
    base = "/fs/" + quote(base_dir.rstrip("\\/") + os.sep, safe="") + "/"
    tag = f'<base href="{base}">'
    m = re.search(r"<head[^>]*>", html, re.I)
    if m:
        return html[:m.end()] + tag + html[m.end():]
    return tag + html


def save_preview(content: str, base_dir: str) -> str:
    os.makedirs(PREVIEW_DIR, exist_ok=True)
    token = uuid.uuid4().hex
    with open(
        os.path.join(PREVIEW_DIR, token + ".html"),
        "w",
        encoding="utf-8",
        newline="\n",
    ) as f:
        f.write(content)
    with PREVIEW_LOCK:
        PREVIEW_MAP[token] = base_dir
        if len(PREVIEW_MAP) > 80:
            for k in list(PREVIEW_MAP)[:30]:
                PREVIEW_MAP.pop(k, None)
                try:
                    os.remove(os.path.join(PREVIEW_DIR, k + ".html"))
                except OSError:
                    pass
    return token


def load_preview(token: str) -> tuple[str, str]:
    if not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        return "", ""
    fp = os.path.join(PREVIEW_DIR, token + ".html")
    if not os.path.isfile(fp):
        return "", ""
    with open(fp, "r", encoding="utf-8", errors="replace") as f:
        html = f.read()
    with PREVIEW_LOCK:
        base_dir = PREVIEW_MAP.get(token, "")
    return html, base_dir


_WIN_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class _BadRequestError(ValueError):
    """输入数据不合法（统一返回 HTTP 400 友好提示）。"""


def _sanitize_filename(filename: str, default_stem: str = "file") -> tuple[str, str]:
    base = os.path.basename(filename or default_stem)
    stem, ext = os.path.splitext(base)
    stem = (
        "".join(c for c in stem if ord(c) >= 32 and c not in '\\/:*?"<>|')
        .strip()
        .rstrip(".")
    )
    if not stem or stem.upper() in _WIN_RESERVED_NAMES:
        stem = f"_{stem}" if stem else default_stem
    ext = "".join(c for c in ext if ord(c) >= 32 and c not in '\\/:*?"<>|').lower()
    return stem, ext


def _unique_out_path(filename: str, suffix: str = "_clean") -> str:
    stem, ext = _sanitize_filename(filename or "output", "file")
    out_d = output_dir()
    cand = os.path.join(out_d, f"{stem}{suffix}{ext}")
    idx = 2
    while os.path.exists(cand):
        cand = os.path.join(out_d, f"{stem}{suffix}_{idx}{ext}")
        idx += 1
    return cand


def _compute_diff(old: str, new: str) -> list[dict]:
    """生成轻量级文本 diff 段，供前端高亮显示改动。"""
    if len(old) > 12000 or len(new) > 12000:
        return [{"op": "eq", "text": new}]
    sm = difflib.SequenceMatcher(None, old, new, autojunk=False)
    ops = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            ops.append({"op": "eq", "text": new[j1:j2]})
        elif tag == "insert":
            ops.append({"op": "ins", "text": new[j1:j2]})
        elif tag == "delete":
            ops.append({"op": "del", "text": old[i1:i2]})
        elif tag == "replace":
            ops.append({"op": "del", "text": old[i1:i2]})
            ops.append({"op": "ins", "text": new[j1:j2]})
    return ops


def _decode_text_bytes(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _decode_b64_payload(data_b64: str) -> bytes:
    if not isinstance(data_b64, str) or not data_b64.strip():
        raise _BadRequestError("上传的文件内容为空")
    try:
        raw = base64.b64decode(data_b64, validate=True)
    except (binascii.Error, ValueError):
        raise _BadRequestError("文件 Base64 数据无效，请重新选择文件")
    if not raw:
        raise _BadRequestError("上传的文件内容为空")
    return raw


def _image_dims(path: str) -> tuple[int, int]:
    try:
        from PIL import Image

        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception:
        return 0, 0


def _inject_token(html: bytes, token: str) -> bytes:
    """把本次启动的随机令牌写进页面。

    跨站页面读不到同源的响应体（本服务不下发任何 CORS 头），所以它拿不到这个值；
    但它能用 no-cors / 表单直接 POST 过来 —— 那个没有令牌就被 403 挡掉。
    """
    snippet = (
        "<script>window.__DEAI_TOKEN__=%s;</script>" % json.dumps(token)
    ).encode("utf-8")
    idx = html.lower().find(b"</head>")
    if idx < 0:
        return snippet + html
    return html[:idx] + snippet + html[idx:]


class AppState:
    def __init__(self, auto_shutdown: bool = True):
        self.auto_shutdown = auto_shutdown
        self.started_at = time.monotonic()
        self.last_ping = self.started_at
        self.bye_at = None
        self.seen_client = False
        self.lock = threading.Lock()
        self.token = uuid.uuid4().hex
        self.rule_count, self.rule_warns, self.rule_path = custom.install()

    def touch(self):
        with self.lock:
            self.seen_client = True
            self.last_ping = time.monotonic()
            self.bye_at = None

    def mark_bye(self):
        with self.lock:
            self.bye_at = time.monotonic()

    def should_exit(self) -> bool:
        if not self.auto_shutdown:
            return False
        now = time.monotonic()
        with self.lock:
            if self.bye_at is not None and now - self.bye_at > 2.5:
                return True
            if self.seen_client and now - self.last_ping > HEARTBEAT_IDLE_TIMEOUT:
                return True
            if not self.seen_client and now - self.started_at > NO_CLIENT_TIMEOUT:
                return True
        return False


def _make_handler(state: AppState):
    res_dir = resource_dir()
    static_dir = os.path.join(res_dir, "static")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _send_bytes(
            self,
            body: bytes,
            content_type: str,
            status: int = 200,
            extra_headers: dict[str, str] | None = None,
        ):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            hdrs = extra_headers or {}
            if "X-Frame-Options" not in hdrs and "Content-Security-Policy" not in hdrs:
                self.send_header("X-Frame-Options", "SAMEORIGIN")
            for k, v in hdrs.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, obj: dict, status: int = 200):
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(data, "application/json; charset=utf-8", status)

        def _read_json(self) -> dict:
            try:
                n = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                raise _BadRequestError("无效的 Content-Length 请求头")
            if n <= 0:
                return {}
            if n > MAX_UPLOAD_BYTES:
                raise _BadRequestError("上传体积超过 60MB 限制")
            raw = self.rfile.read(n)
            try:
                obj = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise _BadRequestError("请求 JSON 格式无效")
            if not isinstance(obj, dict):
                raise _BadRequestError("请求体必须为 JSON 对象")
            return obj

        def _guard_host(self) -> bool:
            """所有 GET/POST 均校验 Host 必须为本机回环地址，彻底阻断 DNS Rebinding。"""
            allowed = self._expect_hosts()
            host = (self.headers.get("Host") or "").strip().lower()
            if host and host not in allowed:
                return self._reject("Host 不是本机回环地址，已拒绝")
            return True

        def _drain_body(self):
            """吃掉请求体：不读就会在 keep-alive 连接上残留，
            下一次请求行变成 '{}GET /api/...' 直接 501。"""
            try:
                n = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                return
            if 0 < n <= MAX_UPLOAD_BYTES:
                try:
                    self.rfile.read(n)
                except Exception:
                    pass

        def _expect_hosts(self) -> set[str]:
            """本次监听的端口上，合法的 Host / Origin 取值。"""
            port = self.server.server_address[1]
            return {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}

        def _token_ok(self, query: str = "") -> bool:
            got = (self.headers.get("X-DeAI-Token") or "").strip()
            if not got and query:
                got = (parse_qs(query).get("token") or [""])[0].strip()
            return bool(got) and hmac.compare_digest(got, state.token)

        def _reject(self, msg: str) -> bool:
            """拒绝请求时要连请求体一起吃掉，否则 keep-alive 连接会失效。

            实测：不带令牌 POST /api/unlock/delete 拿到 403 后，没读走的 JSON 体
            会残留在同一个连接上，下一次请求行变成 '{"path":...}POST' → 501。
            读干净之后连接可以继续复用，不用把整条连接丢掉。
            """
            self._drain_body()
            self._send_json({"error": msg}, 403)
            return False

        def _guard_write(self, query: str = "") -> bool:
            """写操作的三道闸门：Host 回环 / Origin 同源 / 一次性令牌。

            这个服务监听本机随机端口，而任何网页都能对它发 no-cors 或表单 POST：
            不校验的话，一个恶意页面就能 POST /api/unlock/delete 永久删文件、
            /api/unlock/kill 结束进程、/api/set-output 改保存目录。
            Host 校验顺带挡掉 DNS rebinding（域名解析到 127.0.0.1）。
            """
            allowed = self._expect_hosts()
            host = (self.headers.get("Host") or "").strip().lower()
            if host and host not in allowed:
                return self._reject("Host 不是本机回环地址，已拒绝")
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                netloc = urlparse(origin).netloc.lower()
                if netloc not in allowed:
                    return self._reject("跨站请求已拒绝（Origin 不是本机同源）")
            if not self._token_ok(query):
                return self._reject("缺少本地校验令牌，刷新一下页面再试")
            return True

        def _require_license(self, drain: bool = False) -> bool:
            """未激活或卡密失效时，统一拦截所有业务接口。"""
            lic = licensing.current_status()
            if lic.get("valid"):
                return True
            if drain:
                self._drain_body()
            self._send_json(
                {
                    "error": lic.get("reason") or "软件尚未激活，请先输入授权卡密",
                    "license_locked": True,
                    "license": lic,
                },
                403,
            )
            return False

        def do_GET(self):
            if not self._guard_host():
                return
            parsed = urlparse(self.path)
            path = parsed.path

            if path in ("/", "/index.html"):
                state.touch()
                fp = os.path.join(static_dir, "index.html")
                if not os.path.exists(fp):
                    self._send_bytes(b"index.html not found", "text/plain", 404)
                    return
                with open(fp, "rb") as f:
                    html = f.read()
                self._send_bytes(
                    _inject_token(html, state.token), "text/html; charset=utf-8"
                )
                return

            if path == "/logo.png":
                fp = os.path.join(static_dir, "logo.png")
                if os.path.isfile(fp):
                    with open(fp, "rb") as f:
                        self._send_bytes(f.read(), "image/png")
                    return
                self._send_bytes(b"", "image/png", 404)
                return

            if path == "/favicon.ico":
                for cand in (
                    os.path.join(custom.app_dir(), "icon.ico"),
                    os.path.join(res_dir, "icon.ico"),
                ):
                    if os.path.exists(cand):
                        with open(cand, "rb") as f:
                            self._send_bytes(f.read(), "image/x-icon")
                        return
                self._send_bytes(b"", "image/x-icon", 404)
                return

            if path == "/api/license":
                state.touch()
                self._send_json(licensing.current_status())
                return

            if path == "/api/info":
                state.touch()
                lic = licensing.current_status()
                self._send_json(
                    {
                        "app_name": __app_name__,
                        "app_en": __app_en__,
                        "author": __author__,
                        "version": __version__,
                        "rule_count": state.rule_count,
                        "rule_warns": state.rule_warns,
                        "rule_path": state.rule_path,
                        "output_dir": output_dir(),
                        "app_dir": custom.app_dir(),
                        "code_exts": sorted(CODE_EXT),
                        "img_exts": sorted(IMG_EXT),
                        "av_exts": sorted(AV_EXT),
                        "llm": llmops.mask_config(llmops.get_llm_config()),
                        "llm_presets": llmops.LLM_PRESETS,
                        "ffmpeg": avops.get_ffmpeg_status(),
                        "license": lic,
                    }
                )
                return

            if path == "/api/llm/config":
                state.touch()
                self._send_json(
                    {
                        "config": llmops.mask_config(llmops.get_llm_config()),
                        "presets": llmops.LLM_PRESETS,
                    }
                )
                return

            if path == "/api/av/status":
                state.touch()
                self._send_json(avops.get_ffmpeg_status())
                return

            if not self._require_license():
                return

            if path == "/api/rules":
                state.touch()
                txt, rp = custom.read_text()
                self._send_json(
                    {
                        "text": txt,
                        "path": rp,
                        "count": state.rule_count,
                        "warns": state.rule_warns,
                    }
                )
                return

            if path == "/api/sample":
                state.touch()
                qs = parse_qs(parsed.query)
                kind = (qs.get("kind") or ["text"])[0]
                fname = "ai_sample.cpp" if kind == "code" else "ai_sample.txt"
                fp = os.path.join(res_dir, "samples", fname)
                if not os.path.exists(fp):
                    self._send_json({"error": f"找不到示例文件：{fname}"}, 404)
                    return
                self._send_json(
                    {
                        "filename": fname,
                        "text": textops.read_text_file(fp),
                    }
                )
                return

            if path == "/api/recent":
                state.touch()
                self._send_json({"files": recent_pages()})
                return

            if path == "/api/outputs":
                state.touch()
                self._send_json({"dir": output_dir(), "files": recent_outputs()})
                return

            if path.startswith("/preview/"):
                state.touch()
                token = path[len("/preview/"):].strip("/").split("/")[0]
                html, base_dir = load_preview(token)
                if not html:
                    self._send_bytes(
                        "预览已过期，点一下「预览」重新生成".encode("utf-8"),
                        "text/plain; charset=utf-8",
                        404,
                    )
                    return
                self._send_bytes(
                    _inject_base(html, base_dir).encode("utf-8"),
                    "text/html; charset=utf-8",
                    extra_headers={
                        "Content-Security-Policy": "sandbox allow-scripts; frame-ancestors 'self'"
                    },
                )
                return

            if path.startswith("/fs/"):
                state.touch()
                from urllib.parse import unquote

                target = unquote(path[4:])
                fp = os.path.abspath(target.replace("/", os.sep))
                if not os.path.isfile(fp) or not is_allowed(fp):
                    self._send_bytes(b"", "text/plain", 404)
                    return
                ctype = mimetypes.guess_type(fp)[0] or "application/octet-stream"
                try:
                    with open(fp, "rb") as f:
                        body = f.read()
                except OSError:
                    self._send_bytes(b"", "text/plain", 404)
                    return
                self._send_bytes(body, ctype)
                return

            self._send_json({"error": "Not found"}, 404)

        def do_POST(self):
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                if path == "/api/ping":
                    self._drain_body()
                    state.touch()
                    self._send_json({"ok": True})
                    return

                if path == "/api/bye":
                    if not self._token_ok(parsed.query):
                        self._reject("缺少本地校验令牌，已忽略退出请求")
                        return
                    self._drain_body()
                    state.mark_bye()
                    self._send_json({"ok": True})
                    return

                if not self._guard_write(parsed.query):
                    return

                state.touch()
                body = self._read_json()

                if path == "/api/license/activate":
                    key_str = str(body.get("key", ""))
                    res = licensing.activate(key_str)
                    if not res.get("valid"):
                        self._send_json(
                            {
                                "ok": False,
                                "error": res.get("reason") or "卡密无效",
                                "license": res,
                            },
                            400,
                        )
                        return
                    self._send_json({"ok": True, "license": res})
                    return

                if path == "/api/license/deactivate":
                    res = licensing.deactivate()
                    self._send_json({"ok": True, "license": res})
                    return

                if not self._require_license():
                    return

                if path == "/api/read":
                    src = str(body.get("path", ""))
                    if not src or not os.path.isfile(src) or not is_allowed(src):
                        self._send_json(
                            {"error": "文件不存在，或不在桌面 / 文档 / output 里"}, 400
                        )
                        return
                    if os.path.splitext(src)[1].lower() not in (".html", ".htm"):
                        self._send_json({"error": "只支持 .html / .htm"}, 400)
                        return
                    if os.path.getsize(src) > MAX_UPLOAD_BYTES:
                        self._send_json({"error": "文件太大"}, 400)
                        return
                    with open(src, "rb") as f:
                        raw = f.read()
                    txt = _decode_text_bytes(raw)
                    preview = codeops.collapse_data_uris(txt)
                    self._send_json(
                        {
                            "path": src,
                            "name": os.path.basename(src),
                            "dir": os.path.dirname(src),
                            "text": preview,
                            "has_folded": preview != txt,
                            "folds": codeops.fold_items(txt),
                            "size": len(raw),
                            "text_size": len(txt),
                        }
                    )
                    return

                if path == "/api/read-upload":
                    raw = _decode_b64_payload(body.get("data_b64", ""))
                    txt = _decode_text_bytes(raw)
                    preview = codeops.collapse_data_uris(txt)
                    self._send_json(
                        {
                            "filename": body.get("filename", ""),
                            "text": preview,
                            "has_folded": preview != txt,
                            "folds": codeops.fold_items(txt),
                            "text_size": len(txt),
                        }
                    )
                    return

                if path == "/api/save-text":
                    txt = str(body.get("text", ""))
                    if not txt.strip():
                        self._send_json({"error": "还没有可保存的内容"}, 400)
                        return
                    raw_name = str(body.get("filename", "")).strip() or "cleaned.txt"
                    stem, ext = _sanitize_filename(raw_name, "cleaned")
                    name = f"{stem}{ext or '.txt'}"
                    dst = _unique_out_path(name, "")
                    with open(dst, "w", encoding="utf-8", newline="\n") as f:
                        f.write(txt if txt.endswith("\n") else txt + "\n")
                    self._send_json(
                        {
                            "out_path": dst,
                            "out_name": os.path.basename(dst),
                            "bytes": os.path.getsize(dst),
                            "dir": output_dir(),
                        }
                    )
                    return

                if path == "/api/doctext":
                    src = str(body.get("path", ""))
                    if not src or not os.path.isfile(src) or not is_allowed(src):
                        self._send_json(
                            {"error": "文件不存在，或不在桌面 / 文档 / output 里"},
                            400,
                        )
                        return
                    text, note = extract_doc_text(src)
                    self._send_json({"text": text, "note": note, "path": src})
                    return

                if path == "/api/pick-folder":
                    cur = str(body.get("current", "")) or output_dir()
                    picked = _pick_folder_native(cur)
                    if not picked:
                        self._send_json({"dir": "", "cancelled": True})
                        return
                    ok, real = set_output_dir(picked)
                    self._send_json(
                        {
                            "dir": real if ok else "",
                            "cancelled": False,
                            "error": "" if ok else "这个文件夹写不进去，换一个试试",
                        }
                    )
                    return

                if path == "/api/set-output":
                    ok, real = set_output_dir(str(body.get("dir", "")))
                    self._send_json(
                        {
                            "ok": ok,
                            "dir": real,
                            "error": "" if ok else "这个文件夹写不进去，换一个试试",
                        }
                    )
                    return

                if path == "/api/preview":
                    content = str(body.get("content", ""))
                    base_dir = str(body.get("dir", ""))
                    if not content.strip():
                        self._send_json({"error": "还没有可预览的内容"}, 400)
                        return
                    token = save_preview(content, base_dir)
                    self._send_json({"url": f"/preview/{token}", "token": token})
                    return

                if path == "/api/text":
                    src = str(body.get("text", "")).strip()
                    if not src:
                        self._send_json({"error": "请先输入或拖入文本"}, 400)
                        return
                    style = str(body.get("style", "academic"))
                    strength = max(0, min(3, int(body.get("strength", 2))))
                    seed = int(body.get("seed", 42))
                    human_touch = bool(body.get("human_touch", False))
                    before = score.analyze(src)
                    res = textops.humanize(
                        src,
                        style=style,
                        strength=strength,
                        seed=seed,
                        human_touch=human_touch,
                    )
                    after = score.analyze(res["text"])
                    self._send_json(
                        {
                            "text": res["text"],
                            "hits": res["hits"],
                            "zw_removed": res.get("zw_removed", 0),
                            "before": before,
                            "after": after,
                            "diff": _compute_diff(src, res["text"]),
                        }
                    )
                    return

                if path == "/api/code":
                    src = str(body.get("code", "")).rstrip("\n")
                    if not src.strip():
                        self._send_json({"error": "请先粘贴或拖入源代码"}, 400)
                        return
                    lang = str(body.get("lang", "auto"))
                    strength = max(0, min(3, int(body.get("strength", 2))))
                    seed = int(body.get("seed", 42))
                    rename = bool(body.get("rename", True))
                    scrub_images = bool(body.get("scrub_images", True))
                    r = codeops.deai_code(
                        src,
                        lang=lang,
                        strength=strength,
                        seed=seed,
                        rename=rename,
                        scrub_images=scrub_images,
                    )
                    family, sub = codeops.detect_lang(src, lang)
                    kinds = {}
                    for _s, _e, reason in r["removed_comments"]:
                        kinds[reason] = kinds.get(reason, 0) + 1
                    preview = codeops.collapse_data_uris(r["text"])
                    folded = preview != r["text"]
                    self._send_json(
                        {
                            "text": preview if folded else r["text"],
                            "has_folded": folded,
                            "folds": codeops.fold_items(r["text"]),
                            "text_size": len(r["text"]),
                            "before": r["before"],
                            "after": r["after"],
                            "removed_count": len(r["removed_comments"]),
                            "comment_kinds": kinds,
                            "renames": r["renames"],
                            "renamed_hits": r["renamed_hits"],
                            "web_fixes": r.get("web_fixes", []),
                            "embedded_images": r.get("embedded_images", {}),
                            "lang_family": family,
                            "lang_sub": sub,
                            "lang_ext": codeops.suggest_ext(family, sub),
                        }
                    )
                    return

                if path == "/api/image/inspect":
                    filename = str(body.get("filename", "image.jpg"))
                    ext = os.path.splitext(filename)[1].lower()
                    if ext not in IMG_EXT:
                        self._send_json({"error": f"不支持的图片格式：{ext}"}, 400)
                        return
                    raw = _decode_b64_payload(body.get("data_b64", ""))
                    detail = mediaops.inspect_image_detail(raw, filename)
                    preview_b64 = ""
                    preview_mime = ""
                    if ext in (".tif", ".tiff", ".bmp"):
                        try:
                            import io as _io
                            from PIL import Image, ImageOps

                            with Image.open(_io.BytesIO(raw)) as im:
                                im_t = ImageOps.exif_transpose(im)
                                pbuf = _io.BytesIO()
                                im_t.save(pbuf, format="PNG")
                                preview_b64 = base64.b64encode(pbuf.getvalue()).decode("ascii")
                                preview_mime = "image/png"
                        except Exception:
                            pass
                    self._send_json(
                        {
                            "detail": detail,
                            "preview_b64": preview_b64,
                            "preview_mime": preview_mime,
                        }
                    )
                    return

                if path == "/api/image":
                    filename = str(body.get("filename", "image.jpg"))
                    ext = os.path.splitext(filename)[1].lower()
                    if ext not in IMG_EXT:
                        self._send_json({"error": f"不支持的图片格式：{ext}"}, 400)
                        return
                    raw = _decode_b64_payload(body.get("data_b64", ""))
                    mode = str(body.get("mode", "reencode"))
                    if mode not in ("reencode", "strip"):
                        mode = "reencode"
                    preset = str(body.get("preset", "")).strip().lower()
                    if not preset:
                        preset = "strip" if mode == "strip" else "custom"
                    if preset not in ("strip", "gentle", "balanced", "strong", "custom"):
                        preset = "balanced"
                    noise = max(0.0, min(6.0, float(body.get("noise", 1.0))))
                    quality = max(25, min(100, int(body.get("quality", 92))))
                    crop_pct = max(0.0, min(10.0, float(body.get("crop_pct", 0.0))))
                    if crop_pct == 0.0 and body.get("crops", False):
                        crop_pct = 0.4
                    rotate_deg = max(0.0, min(3.0, float(body.get("rotate_deg", 0.0))))
                    color_jitter = max(0.0, min(0.08, float(body.get("color_jitter", 0.0))))
                    rescale_pct = max(0.0, min(100.0, float(body.get("rescale_pct", 0.0))))
                    jpeg_roundtrip = bool(body.get("jpeg_roundtrip", False))
                    out_format = str(body.get("out_format", "keep")).strip().lower() or "keep"
                    max_dim = max(0, min(16000, int(body.get("max_dim", 0) or 0)))
                    target_kb = max(0, min(50000, int(body.get("target_kb", 0) or 0)))
                    mask_ops = body.get("mask_ops") if isinstance(body.get("mask_ops"), list) else None
                    seed_val = body.get("seed", None)
                    seed = int(seed_val) if seed_val is not None and str(seed_val).strip() != "" else None

                    fmt_ext_map = {
                        "jpg": ".jpg",
                        "jpeg": ".jpg",
                        "png": ".png",
                        "webp": ".webp",
                        "avif": ".avif",
                        "tiff": ".tiff",
                        "tif": ".tiff",
                        "bmp": ".bmp",
                    }
                    out_filename = filename
                    if out_format in fmt_ext_map:
                        stem = os.path.splitext(filename)[0] or "image"
                        out_filename = stem + fmt_ext_map[out_format]

                    with tempfile.TemporaryDirectory() as td:
                        src_p = os.path.join(td, "input" + ext)
                        with open(src_p, "wb") as f:
                            f.write(raw)
                        try:
                            from PIL import Image

                            with Image.open(src_p) as im:
                                im.verify()
                        except Exception:
                            raise _BadRequestError(
                                "无法识别的图片文件，请确认图片未损坏且与后缀匹配"
                            )
                        before_info = mediaops.inspect(src_p)
                        dst_p = _unique_out_path(out_filename, "_clean")
                        try:
                            rep = mediaops.scrub_image_pro(
                                src_p,
                                dst_p,
                                preset=preset,
                                mode=mode,
                                noise=noise,
                                quality=quality,
                                crop_pct=crop_pct,
                                rotate_deg=rotate_deg,
                                color_jitter=color_jitter,
                                rescale_pct=rescale_pct,
                                jpeg_roundtrip=jpeg_roundtrip,
                                out_format=out_format,
                                max_dim=max_dim,
                                target_kb=target_kb,
                                mask_ops=mask_ops,
                                seed=seed,
                            )
                            dst_p = rep["dst"]
                        except Exception as e:
                            if os.path.exists(dst_p):
                                try:
                                    os.remove(dst_p)
                                except OSError:
                                    pass
                            raise _BadRequestError(f"图片处理失败：{e}")
                        after_info = mediaops.inspect(dst_p)
                        with open(dst_p, "rb") as f:
                            out_bytes = f.read()

                    out_ext = os.path.splitext(dst_p)[1].lower()
                    mime = rep.get("mime") or mimetypes.guess_type(dst_p)[0] or "application/octet-stream"
                    preview_out_b64 = ""
                    preview_out_mime = ""
                    if out_ext in (".tif", ".tiff", ".bmp"):
                        try:
                            import io as _io
                            from PIL import Image

                            with Image.open(_io.BytesIO(out_bytes)) as im:
                                pbuf = _io.BytesIO()
                                im.save(pbuf, format="PNG")
                                preview_out_b64 = base64.b64encode(pbuf.getvalue()).decode("ascii")
                                preview_out_mime = "image/png"
                        except Exception:
                            pass

                    self._send_json(
                        {
                            "report": rep,
                            "before_findings": before_info["findings"],
                            "after_findings": after_info["findings"],
                            "before_detail": rep.get("before_detail"),
                            "after_detail": rep.get("after_detail"),
                            "metrics": rep.get("metrics"),
                            "actions": rep.get("actions", []),
                            "out_path": dst_p,
                            "out_name": os.path.basename(dst_p),
                            "mime": mime,
                            "out_b64": base64.b64encode(out_bytes).decode("ascii"),
                            "preview_out_b64": preview_out_b64,
                            "preview_out_mime": preview_out_mime,
                            "dims_in": list(rep.get("dims_in", [0, 0])),
                            "dims_out": list(rep.get("dims_out", [0, 0])),
                        }
                    )
                    return

                if path == "/api/doc":
                    filename = str(body.get("filename", "doc.docx"))
                    ext = os.path.splitext(filename)[1].lower()
                    if ext not in DOC_EXT:
                        self._send_json({"error": f"不支持的文档格式：{ext}"}, 400)
                        return
                    raw = _decode_b64_payload(body.get("data_b64", ""))
                    if ext == ".pdf":
                        if b"%PDF-" not in raw[:1024]:
                            raise _BadRequestError(
                                "不是有效的 PDF 文件（缺少 %PDF 文件头）"
                            )
                    elif not raw.startswith(b"PK\x03\x04"):
                        raise _BadRequestError(
                            f"不是有效的 Office {ext} 文档（文件头已损坏）"
                        )
                    author = str(body.get("author", "User"))
                    pdf_mode = str(body.get("pdf_mode", "deep")).strip().lower()
                    if pdf_mode not in ("deep", "compat"):
                        pdf_mode = "deep"
                    scrub_images = bool(body.get("scrub_images", True))

                    with tempfile.TemporaryDirectory() as td:
                        src_p = os.path.join(td, "input" + ext)
                        with open(src_p, "wb") as f:
                            f.write(raw)
                        before_info = mediaops.inspect(src_p)
                        dst_p = _unique_out_path(filename, "_clean")
                        try:
                            if ext == ".pdf":
                                rep = mediaops.scrub_pdf(
                                    src_p,
                                    dst_p,
                                    mode=pdf_mode,
                                    scrub_images=scrub_images,
                                )
                            else:
                                rep = mediaops.scrub_office(
                                    src_p,
                                    dst_p,
                                    author=author,
                                    scrub_media=scrub_images,
                                )
                        except zipfile.BadZipFile:
                            if os.path.exists(dst_p):
                                try:
                                    os.remove(dst_p)
                                except OSError:
                                    pass
                            raise _BadRequestError(
                                "Office 文档内部 ZIP 结构已损坏，无法读取"
                            )
                        after_info = mediaops.inspect(dst_p)
                        with open(dst_p, "rb") as f:
                            out_bytes = f.read()

                    mime = mimetypes.guess_type(dst_p)[0] or "application/octet-stream"
                    self._send_json(
                        {
                            "removed": rep["removed"],
                            "engine": rep.get("engine", "ooxml" if ext != ".pdf" else pdf_mode),
                            "images_scrubbed": rep.get("images_scrubbed", 0),
                            "before_findings": before_info["findings"],
                            "after_findings": after_info["findings"],
                            "bytes_in": len(raw),
                            "bytes_out": len(out_bytes),
                            "is_pdf": ext == ".pdf",
                            "out_path": dst_p,
                            "out_name": os.path.basename(dst_p),
                            "mime": mime,
                            "out_b64": base64.b64encode(out_bytes).decode("ascii"),
                        }
                    )
                    return

                if path == "/api/llm/config":
                    saved = llmops.save_llm_config(body)
                    self._send_json(
                        {
                            "config": llmops.mask_config(saved),
                            "presets": llmops.LLM_PRESETS,
                        }
                    )
                    return

                if path == "/api/llm/test":
                    res = llmops.test_connection(body)
                    self._send_json(res)
                    return

                if path == "/api/text/llm":
                    txt = str(body.get("text", ""))
                    if not txt.strip():
                        self._send_json({"error": "请先输入或导入要精修的文本"}, 400)
                        return
                    style = str(body.get("style", "academic"))
                    strength = max(1, min(3, int(body.get("strength", 2))))
                    run_rules_first = bool(body.get("run_rules_first", True))
                    seed = int(body.get("seed", 42))
                    cfg = body.get("config") if isinstance(body.get("config"), dict) else None
                    try:
                        r = llmops.rewrite_text(
                            txt,
                            style=style,
                            strength=strength,
                            cfg=cfg,
                            run_rules_first=run_rules_first,
                            seed=seed,
                        )
                    except (ValueError, RuntimeError, OSError) as e:
                        raise _BadRequestError(str(e))
                    r["diff"] = _compute_diff(txt, r["text"])
                    self._send_json(r)
                    return

                if path == "/api/av/ffmpeg":
                    fp = str(body.get("path", "")).strip()
                    try:
                        st = avops.save_ffmpeg_path(fp)
                    except (ValueError, FileNotFoundError, RuntimeError) as e:
                        raise _BadRequestError(str(e))
                    self._send_json(st)
                    return

                if path == "/api/av/inspect":
                    fpath = str(body.get("path", "")).strip()
                    if fpath:
                        if not os.path.isfile(fpath):
                            raise _BadRequestError("文件不存在或无法读取")
                        ext = os.path.splitext(fpath)[1].lower()
                        if ext not in AV_EXT:
                            raise _BadRequestError(f"不支持的音视频格式：{ext}")
                        info = avops.inspect_media(fpath)
                        self._send_json(info)
                        return
                    filename = str(body.get("filename", "")).strip()
                    ext = os.path.splitext(filename)[1].lower()
                    if ext not in AV_EXT:
                        raise _BadRequestError(f"不支持的音视频格式：{ext}")
                    raw = _decode_b64_payload(body.get("data_b64", ""))
                    with tempfile.TemporaryDirectory() as td:
                        tmp_p = os.path.join(td, "input" + ext)
                        with open(tmp_p, "wb") as f:
                            f.write(raw)
                        info = avops.inspect_media(tmp_p)
                    info["file"] = filename
                    self._send_json(info)
                    return

                if path == "/api/av/scrub":
                    mode = str(body.get("mode", "remux")).strip().lower()
                    if mode not in ("remux", "reencode"):
                        mode = "remux"
                    strip_audio = bool(body.get("strip_audio", False))
                    video_crf = max(14, min(35, int(body.get("video_crf", 21))))
                    audio_perturb = bool(body.get("audio_perturb", True))
                    fpath = str(body.get("path", "")).strip()
                    if fpath:
                        if not os.path.isfile(fpath):
                            raise _BadRequestError("源文件不存在或无法读取")
                        ext = os.path.splitext(fpath)[1].lower()
                        if ext not in AV_EXT:
                            raise _BadRequestError(f"不支持的音视频格式：{ext}")
                        dst_p = _unique_out_path(os.path.basename(fpath), "_clean")
                        try:
                            res = avops.scrub_media(
                                fpath,
                                dst_p,
                                mode=mode,
                                strip_audio=strip_audio,
                                video_crf=video_crf,
                                audio_perturb=audio_perturb,
                            )
                        except Exception as e:
                            if os.path.exists(dst_p):
                                try:
                                    os.remove(dst_p)
                                except OSError:
                                    pass
                            raise _BadRequestError(f"音视频处理失败：{e}")
                        self._send_json(res)
                        return
                    filename = str(body.get("filename", "")).strip()
                    ext = os.path.splitext(filename)[1].lower()
                    if ext not in AV_EXT:
                        raise _BadRequestError(f"不支持的音视频格式：{ext}")
                    raw = _decode_b64_payload(body.get("data_b64", ""))
                    dst_p = _unique_out_path(filename, "_clean")
                    with tempfile.TemporaryDirectory() as td:
                        src_p = os.path.join(td, "input" + ext)
                        with open(src_p, "wb") as f:
                            f.write(raw)
                        try:
                            res = avops.scrub_media(
                                src_p,
                                dst_p,
                                mode=mode,
                                strip_audio=strip_audio,
                                video_crf=video_crf,
                                audio_perturb=audio_perturb,
                            )
                        except Exception as e:
                            if os.path.exists(dst_p):
                                try:
                                    os.remove(dst_p)
                                except OSError:
                                    pass
                            raise _BadRequestError(f"音视频处理失败：{e}")
                    self._send_json(res)
                    return

                if path == "/api/batch/scan-folder":
                    folder = str(body.get("folder", "")).strip()
                    if not folder or not os.path.isdir(folder):
                        raise _BadRequestError("文件夹不存在")
                    danger = unlocker.dangerous_path_reason(folder)
                    if danger:
                        raise _BadRequestError(f"拒绝扫描受保护目录：{danger}")
                    skip_dirs = {
                        ".git", ".svn", ".hg", "node_modules", "__pycache__",
                        ".venv", "venv", "env", ".mypy_cache", ".pytest_cache",
                        "dist", "build", ".idea", ".vscode",
                    }
                    found_files = []
                    truncated = False
                    limit = 500
                    abs_root = os.path.abspath(folder)
                    for root, dirs, files in os.walk(abs_root):
                        dirs[:] = [d for d in dirs if d not in skip_dirs and not d.startswith(".")]
                        for fn in files:
                            fp = os.path.join(root, fn)
                            ext = os.path.splitext(fn)[1].lower()
                            if ext in TEXT_EXT or ext in (".rtf", ".markdown"):
                                kind = "text"
                            elif ext in IMG_EXT:
                                kind = "image"
                            elif ext in DOC_EXT:
                                kind = "doc"
                            elif ext in CODE_EXT:
                                kind = "code"
                            elif ext in AV_EXT:
                                kind = "av"
                            else:
                                continue
                            try:
                                sz = os.path.getsize(fp)
                            except OSError:
                                sz = 0
                            found_files.append(
                                {
                                    "path": fp,
                                    "rel_path": os.path.relpath(fp, abs_root),
                                    "name": fn,
                                    "kind": kind,
                                    "size": sz,
                                }
                            )
                            if len(found_files) >= limit:
                                truncated = True
                                break
                        if truncated:
                            break
                    self._send_json(
                        {
                            "folder": abs_root,
                            "folder_name": os.path.basename(abs_root) or "folder",
                            "files": found_files,
                            "total": len(found_files),
                            "truncated": truncated,
                        }
                    )
                    return

                if path == "/api/batch/process-path":
                    src_p = str(body.get("path", "")).strip()
                    root_folder = str(body.get("root_folder", "")).strip()
                    rel_path = str(body.get("rel_path", "")).strip()
                    if not src_p or not os.path.isfile(src_p):
                        raise _BadRequestError("文件不存在")
                    if root_folder:
                        abs_root = os.path.abspath(root_folder)
                        abs_src = os.path.abspath(src_p)
                        if not os.path.normcase(abs_src).startswith(os.path.normcase(abs_root) + os.sep):
                            raise _BadRequestError("文件路径越界")
                        folder_name = os.path.basename(abs_root) or "batch"
                        safe_rel = os.path.normpath(rel_path or os.path.basename(abs_src)).lstrip("\\/")
                        if safe_rel.startswith(".."):
                            raise _BadRequestError("非法相对路径")
                        mirror_base = os.path.join(output_dir(), f"{folder_name}_clean")
                        dst_p = os.path.join(mirror_base, safe_rel)
                        os.makedirs(os.path.dirname(dst_p), exist_ok=True)
                    else:
                        dst_p = _unique_out_path(os.path.basename(src_p), "_clean")

                    ext = os.path.splitext(src_p)[1].lower()
                    style = str(body.get("style", "academic"))
                    strength = max(0, min(3, int(body.get("strength", 2))))
                    human_touch = bool(body.get("human_touch", False))
                    rename = bool(body.get("rename", True))
                    scrub_images = bool(body.get("scrub_images", True))
                    img_preset = str(body.get("img_preset", "balanced"))
                    img_mode = str(body.get("img_mode", "reencode"))
                    img_noise = float(body.get("img_noise", 1.0))
                    img_quality = int(body.get("img_quality", 92))
                    img_crop_pct = float(body.get("img_crop_pct", 0.0))
                    pdf_mode = str(body.get("pdf_mode", "deep"))
                    av_mode = str(body.get("av_mode", "remux"))

                    if ext in TEXT_EXT or ext in (".rtf", ".markdown"):
                        src_txt = textops.read_text_file(src_p)
                        before = score.analyze(src_txt)
                        r = textops.humanize(
                            src_txt,
                            style=style,
                            strength=strength,
                            seed=int(body.get("seed", 42)),
                            human_touch=human_touch,
                        )
                        after = score.analyze(r["text"])
                        with open(dst_p, "w", encoding="utf-8", newline="\n") as f:
                            f.write(r["text"])
                        self._send_json(
                            {
                                "kind": "text",
                                "out_path": dst_p,
                                "before": before,
                                "after": after,
                                "meta": {"removed": r["hits"] + r["zw_removed"]},
                            }
                        )
                        return

                    if ext in CODE_EXT:
                        src_txt = textops.read_text_file(src_p)
                        r = codeops.deai_code(
                            src_txt,
                            lang="auto",
                            strength=strength,
                            seed=int(body.get("seed", 42)),
                            rename=rename,
                            scrub_images=scrub_images,
                        )
                        with open(dst_p, "w", encoding="utf-8", newline="\n") as f:
                            f.write(r["text"])
                        emb = r.get("embedded_images") or {}
                        self._send_json(
                            {
                                "kind": "code",
                                "out_path": dst_p,
                                "before": r["before"],
                                "after": r["after"],
                                "meta": {
                                    "removed": r.get("removed_count", 0),
                                    "renames": len(r.get("renames") or {}),
                                    "web_fixes": len(r.get("web_fixes") or []),
                                    "embedded": emb.get("cleaned", 0),
                                },
                            }
                        )
                        return

                    if ext in IMG_EXT:
                        rep = mediaops.scrub_image_pro(
                            src_p,
                            dst_p,
                            preset=img_preset,
                            mode=img_mode,
                            noise=img_noise,
                            quality=img_quality,
                            crop_pct=img_crop_pct,
                        )
                        segs = [x for x in rep.get("removed_segments", []) if x not in ("（无）", "无")]
                        self._send_json(
                            {
                                "kind": "image",
                                "out_path": rep["dst"],
                                "meta": {
                                    "removed": len(segs),
                                    "dims": f"{rep['dims_in'][0]}×{rep['dims_in'][1]} → {rep['dims_out'][0]}×{rep['dims_out'][1]}",
                                    "psnr": (rep.get("metrics") or {}).get("psnr"),
                                },
                            }
                        )
                        return

                    if ext in DOC_EXT:
                        if ext == ".pdf":
                            rep = mediaops.scrub_pdf(src_p, dst_p, mode=pdf_mode, scrub_images=scrub_images)
                        else:
                            rep = mediaops.scrub_office(src_p, dst_p, author="User", scrub_media=scrub_images)
                        rem = [x for x in rep.get("removed", []) if x not in ("（无）", "无")]
                        self._send_json(
                            {
                                "kind": "doc",
                                "out_path": dst_p,
                                "meta": {"removed": len(rem)},
                            }
                        )
                        return

                    if ext in AV_EXT:
                        rep = avops.scrub_media(src_p, dst_p, mode=av_mode)
                        self._send_json(
                            {
                                "kind": "av",
                                "out_path": dst_p,
                                "meta": {"removed": len(rep.get("removed", []))},
                            }
                        )
                        return

                    raise _BadRequestError(f"暂不支持的文件类型：{ext}")

                if path == "/api/rules":
                    txt = str(body.get("text", ""))
                    n, warns, rp = custom.save_text(txt)
                    state.rule_count, state.rule_warns, state.rule_path = n, warns, rp
                    self._send_json({"count": n, "warns": warns, "path": rp})
                    return

                if path == "/api/rules/reload":
                    n, warns, rp = custom.install()
                    state.rule_count, state.rule_warns, state.rule_path = n, warns, rp
                    txt, _ = custom.read_text(rp)
                    self._send_json(
                        {"text": txt, "count": n, "warns": warns, "path": rp}
                    )
                    return

                if path == "/api/unlock/inspect":
                    target = str(body.get("path", "")).strip()
                    if not target:
                        self._send_json({"error": "先给一个路径"}, 400)
                        return
                    self._send_json(unlocker.diagnose(target))
                    return

                if path == "/api/unlock/autofix":
                    target = str(body.get("path", "")).strip()
                    if not target:
                        self._send_json({"error": "先给一个路径"}, 400)
                        return
                    self._send_json(
                        unlocker.auto_fix(
                            target,
                            bool(body.get("delete", False)),
                            bool(body.get("recycle", True)),
                            bool(body.get("hard_fallback", False)),
                        )
                    )
                    return

                if path == "/api/unlock/fix":
                    target = str(body.get("path", "")).strip()
                    if not target:
                        self._send_json({"error": "先给一个路径"}, 400)
                        return
                    self._send_json(unlocker.fix_perms(target))
                    return

                if path == "/api/unlock/kill":
                    target = str(body.get("path", "")).strip()
                    if not target:
                        self._send_json({"error": "先给一个路径"}, 400)
                        return
                    self._send_json(unlocker.kill_locks(target))
                    return

                if path == "/api/unlock/delete":
                    target = str(body.get("path", "")).strip()
                    if not target:
                        self._send_json({"error": "先给一个路径"}, 400)
                        return
                    self._send_json(
                        unlocker.delete_path(
                            target,
                            bool(body.get("recycle", True)),
                            bool(body.get("hard_fallback", False)),
                        )
                    )
                    return

                if path == "/api/unlock/shred":
                    target = str(body.get("path", "")).strip()
                    if not target:
                        self._send_json({"error": "先给一个路径"}, 400)
                        return
                    passes = max(1, min(7, int(body.get("passes", 3) or 3)))
                    self._send_json(unlocker.shred_path(target, passes=passes))
                    return

                if path == "/api/unlock/elevate":
                    target = str(body.get("path", "")).strip()
                    action = str(body.get("action", "fix")).strip()
                    if not target:
                        self._send_json({"error": "先给一个路径"}, 400)
                        return
                    if action not in ("fix", "delete", "fixdelete"):
                        self._send_json(
                            {"error": "只支持 fix / delete / fixdelete"}, 400
                        )
                        return
                    self._send_json(
                        unlocker.run_elevated(
                            action, target, bool(body.get("recycle", True))
                        )
                    )
                    return

                if path == "/api/unlock/resolve":
                    name = str(body.get("name", "")).strip()
                    if not name:
                        self._send_json({"error": "没收到文件名"}, 400)
                        return
                    self._send_json({"name": name, "hits": unlocker.find_by_name(name)})
                    return

                if path == "/api/unlock/pick":
                    kind = str(body.get("kind", "file")).strip()
                    cur = str(body.get("current", "")).strip()
                    if kind == "folder":
                        base = os.path.dirname(cur) if os.path.isfile(cur) else cur
                        if not base or not os.path.isdir(base):
                            base = desktop_dir()
                        picked = _pick_folder_native(base)
                    else:
                        base = os.path.dirname(cur) if os.path.isfile(cur) else cur
                        picked = unlocker.pick_file_native(base or desktop_dir())
                    self._send_json({"path": picked, "cancelled": not picked})
                    return

                if path == "/api/open-path":
                    target = str(body.get("path", ""))
                    reveal = bool(body.get("reveal", False))
                    if not target:
                        target = output_dir()
                    abs_target = os.path.abspath(target)
                    key = os.path.normcase(abs_target)
                    allowed = [
                        os.path.normcase(os.path.abspath(output_dir())),
                        os.path.normcase(os.path.abspath(custom.rules_path())),
                    ]
                    ok = any(key == r or key.startswith(r + os.sep) for r in allowed)
                    if not ok or not os.path.exists(abs_target):
                        self._send_json({"error": "路径不存在或不允许打开"}, 400)
                        return
                    if sys.platform == "win32":
                        if reveal and os.path.isfile(abs_target):
                            subprocess.Popen(["explorer", f"/select,{abs_target}"])
                        else:
                            os.startfile(abs_target)
                    self._send_json({"ok": True})
                    return

                self._send_json({"error": "Unknown endpoint"}, 404)
            except _BadRequestError as e:
                self._send_json({"error": str(e)}, 400)
            except Exception:
                self.close_connection = True
                self._send_json(
                    {"error": "处理请求时发生内部错误，请检查输入文件后重试"}, 500
                )

    return Handler


def start_server(port: int = 0, auto_shutdown: bool = True):
    """启动本地 HTTP 服务，返回 (server, url, state)。"""
    state = AppState(auto_shutdown=auto_shutdown)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), _make_handler(state))
    httpd.daemon_threads = True
    actual_port = httpd.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, url, state
