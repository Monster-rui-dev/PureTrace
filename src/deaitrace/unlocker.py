"""文件解锁：诊断 / 修权限 / 结束占用 / 强删。

专门对付「删不掉、说我没权限、0x80004005 未指定错误」这类情况：
  · 属性：只读 / 系统 / 隐藏
  · EFS 加密
  · 重解析点：OneDrive 云占位符（0x9000601A）等
  · 被进程占用（重启管理器精确查 PID）
  · ACL 与所有者

所有动作都在本机完成，不联网。删除默认进回收站，可还原。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

ATTR_FLAGS = [
    (0x0001, "只读"),
    (0x0002, "隐藏"),
    (0x0004, "系统"),
    (0x0010, "目录"),
    (0x0020, "存档"),
    (0x0080, "普通"),
    (0x0100, "临时"),
    (0x0400, "重解析点"),
    (0x0800, "压缩"),
    (0x1000, "脱机"),
    (0x2000, "不索引"),
    (0x4000, "EFS 加密"),
]

CLOUD_TAGS = {
    0x9000601A: "OneDrive 云占位符（仅在线，本地没数据）",
    0x9000601B: "OneDrive 云占位符",
    0x9000601C: "OneDrive 云占位符",
    0x9000601D: "OneDrive 云占位符",
    0x9000601E: "OneDrive 云占位符",
    0x9000601F: "OneDrive 云占位符",
    0x90006020: "OneDrive 云占位符",
    0x9000701A: "OneDrive 云占位符",
}

OTHER_TAGS = {
    0xA0000003: "目录联接 Junction",
    0xA000000C: "符号链接 Symlink",
    0x80000017: "WOF 压缩 / 去重",
    0x8000001A: "WCI / 压缩占位",
}

_TAG_RE = re.compile(r"0x([0-9A-Fa-f]{1,8})")
_BAD_CHARS = set(r'\/:*?"<>|')


def _run(cmd: list[str], timeout: int = 180) -> tuple[int, str]:
    try:
        p = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        raw = (p.stdout or b"") + (p.stderr or b"")
        for enc in ("utf-8", "gbk"):
            try:
                return p.returncode, raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return p.returncode, raw.decode("utf-8", "replace")
    except Exception as exc:
        return -1, str(exc)


def _ps_lit(value: str) -> str:
    """PowerShell 单引号字面量：路径里的单引号必须双写，否则既会读错也会被当成代码。"""
    return "'" + str(value).replace("'", "''") + "'"


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _strip_win_prefix(path: str) -> str:
    r"""剥离 Windows 扩展长度 / 设备路径前缀，防止 \\?\C:\Windows 绕过高危路径拦截。"""
    s = (path or "").strip().strip('"').strip()
    if s.startswith("\\\\?\\UNC\\") or s.startswith("\\\\?\\unc\\"):
        return "\\\\" + s[8:]
    if s.startswith("\\\\?\\") or s.startswith("\\\\.\\"):
        return s[4:]
    return s


def _norm(path: str) -> str:
    cleaned = _strip_win_prefix(path)
    return os.path.normcase(os.path.abspath(cleaned)).rstrip("\\/")


def _drive_roots() -> set[str]:
    roots = set()
    try:
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            d = f"{letter}:"
            if os.path.exists(d + "\\"):
                roots.add(os.path.normcase(d))
    except OSError:
        pass
    return roots


def dangerous_path_reason(path: str) -> str:
    """误粘一个盘符根 / 系统目录 / 系统关键文件就「修复权限 + 删除」是不可逆事故，先拦下来。

    · 磁盘根、C:\\Users、用户主目录、桌面/文档/下载、Program Files 本身拦截；
    · C:\\Windows（含 System32/SysWOW64 等全部子项）及系统保留目录整棵子树拦截，
      防止误对 cmd.exe / kernel32.dll 等系统文件改权限或删除；
    · 桌面、下载等用户目录下的具体文件与子文件夹正常放行。
    """
    raw = (path or "").strip().strip('"').strip()
    if not raw:
        return "路径是空的"
    cleaned = _strip_win_prefix(raw)
    p = _norm(cleaned)
    if p in _drive_roots():
        return f"{raw} 是整块磁盘的根目录，删它等于删整个盘"
    if p.startswith("\\\\") and p.count("\\") <= 3:
        return f"{raw} 是网络共享的根目录"

    win_root = os.environ.get("SystemRoot") or "C:\\Windows"
    sys_drive = os.environ.get("SystemDrive") or "C:"

    subtree_guarded = {
        win_root: "Windows 系统目录",
        os.path.join(sys_drive + "\\", "Recovery"): "系统恢复目录",
        os.path.join(sys_drive + "\\", "System Volume Information"): "系统卷信息目录",
        os.path.join(sys_drive + "\\", "$Recycle.Bin"): "系统回收站目录",
    }
    for folder, label in subtree_guarded.items():
        if not folder:
            continue
        nf = _norm(folder)
        if p == nf:
            return f"{raw} 是{label}本身（不是里面的某个文件），改它的权限会把系统搞坏"
        if p.startswith(nf + os.sep):
            return f"{raw} 位于{label}内部，为防止破坏操作系统，禁止对其修改权限或删除"

    home = os.path.expanduser("~")
    users_root = os.path.dirname(os.path.abspath(home))
    guarded = {
        os.environ.get("ProgramFiles") or "C:\\Program Files": "程序安装目录",
        os.environ.get("ProgramFiles(x86)") or "C:\\Program Files (x86)": "程序安装目录",
        os.environ.get("ProgramData") or "C:\\ProgramData": "系统数据目录",
        users_root: "所有用户配置根目录",
        home: "用户主目录",
    }
    for folder, label in guarded.items():
        if folder and p == _norm(folder):
            return f"{raw} 是{label}本身（不是里面的某个文件），改它的权限会把系统搞坏"
    for name in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music"):
        if p == _norm(os.path.join(home, name)):
            return f"{raw} 是整个「{name}」目录，里面还有别的东西"
    return ""


def _is_reparse_point(path: str) -> bool:
    """是不是重解析点（目录联接 / 符号链接 / 云占位符）。

    Python 3.12 起 NTFS 目录联接的 `os.path.islink()` 返回 **False**，
    只有 `os.path.isjunction()` 才认。旧版只判 islink，于是
    · 联接被当成真目录 → takeown/icacls 带着 /r /T 递归改到目标真实目录；
    · shutil.rmtree 对联接直接抛 OSError；
    · 目录型符号链接走 os.remove 又是 PermissionError。
    这里用属性位兜底，三种情况都能认出来。
    """
    try:
        if os.path.islink(path):
            return True
        isjunction = getattr(os.path, "isjunction", None)
        if isjunction is not None and isjunction(path):
            return True
    except (OSError, ValueError):
        pass
    attr = get_attrs(path) & 0xFFFFFFFF
    return attr != 0xFFFFFFFF and bool(attr & 0x0400)


def _is_real_dir(path: str) -> bool:
    """是目录且不是重解析点（联接 / 符号链接 / 云占位符一律按链接处理）。"""
    return os.path.isdir(path) and not _is_reparse_point(path)


def _long_path(path: str) -> str:
    r"""超过 250 字符时加 \\?\ 前缀，否则 os 层直接 ENOENT。"""
    p = os.path.abspath(path)
    if len(p) < 250 or p.startswith("\\\\?\\"):
        return p
    return ("\\\\?\\UNC\\" + p.lstrip("\\")) if p.startswith("\\\\") else ("\\\\?\\" + p)


def get_attrs(path: str) -> int:
    return ctypes.windll.kernel32.GetFileAttributesW(str(path))


def attrs_labels(value: int) -> list[str]:
    return [name for bit, name in ATTR_FLAGS if value & bit]


def reparse_tag(path: str) -> int:
    """重解析标签。fsutil 输出有中英版本，抓第一个 0x 值最稳。"""
    code, out = _run(["fsutil", "reparsepoint", "query", str(path)])
    if code != 0:
        return 0
    for line in out.splitlines():
        if "0x" not in line:
            continue
        m = _TAG_RE.search(line)
        if m:
            return int(m.group(1), 16)
    return 0


class _RM_UNIQUE_PROCESS(ctypes.Structure):
    _fields_ = [("dwProcessId", wt.DWORD), ("ProcessStartTime", wt.FILETIME)]


class _RM_PROCESS_INFO(ctypes.Structure):
    _fields_ = [
        ("Process", _RM_UNIQUE_PROCESS),
        ("strAppName", wt.WCHAR * 256),
        ("strServiceShortName", wt.WCHAR * 64),
        ("ApplicationType", wt.DWORD),
        ("AppStatus", wt.DWORD),
        ("TSSessionId", wt.DWORD),
        ("bRestartable", wt.BOOL),
    ]


_RM_UNSAFE_TYPES = {
    4: "资源管理器 / 桌面进程",
    1000: "系统判定关不掉的进程（关键进程或权限不足）",
}

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _proc_image_name(pid: int) -> str:
    """按 PID 取真实映像名（explorer.exe 这种）。

    RmGetList 返回的 strAppName 是**显示名**（实测是 'Windows Explorer'、
    'Windows 资源管理器'、'Python'），拿它跟 explorer.exe / svchost.exe 比对
    永远对不上，所以保护名单必须用真实 .exe 名来判。
    """
    pid = int(pid or 0)
    if pid <= 4:
        return ""
    handle = None
    k32 = None
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = wt.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [
            wt.HANDLE,
            wt.DWORD,
            ctypes.c_wchar_p,
            ctypes.POINTER(wt.DWORD),
        ]
        k32.QueryFullProcessImageNameW.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        size = wt.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if not k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ""
        return os.path.basename(buf.value or "")
    except Exception:
        return ""
    finally:
        if handle and k32 is not None:
            try:
                k32.CloseHandle(handle)
            except Exception:
                pass


def who_locks(path: str) -> list[dict]:
    """哪些进程占着它（重启管理器，不需要管理员）。

    返回项：pid / name(显示名) / app_type / critical / exe(真实映像名，可能为空)。
    """
    try:
        rm = ctypes.windll.rstrtmgr
        handle = wt.DWORD()
        key = ctypes.create_unicode_buffer(512)
        if rm.RmStartSession(ctypes.byref(handle), 0, key) != 0:
            return []
        try:
            files = (ctypes.c_wchar_p * 1)(str(path))
            if rm.RmRegisterResources(handle, 1, files, 0, None, 0, None) != 0:
                return []
            need, have, reasons = wt.DWORD(0), wt.DWORD(0), wt.DWORD(0)
            rm.RmGetList(
                handle,
                ctypes.byref(need),
                ctypes.byref(have),
                None,
                ctypes.byref(reasons),
            )
            if need.value == 0:
                return []
            have = wt.DWORD(need.value)
            arr = (_RM_PROCESS_INFO * need.value)()
            if (
                rm.RmGetList(
                    handle,
                    ctypes.byref(need),
                    ctypes.byref(have),
                    arr,
                    ctypes.byref(reasons),
                )
                != 0
            ):
                return []
            out = []
            for i in range(have.value):
                pid = int(arr[i].Process.dwProcessId)
                app_type = int(arr[i].ApplicationType)
                out.append(
                    {
                        "pid": pid,
                        "name": (arr[i].strAppName or "").strip(),
                        "app_type": app_type,
                        "critical": app_type in _RM_UNSAFE_TYPES,
                        "exe": _proc_image_name(pid),
                    }
                )
            return out
        finally:
            rm.RmEndSession(handle)
    except Exception:
        return []


def diagnose(path: str) -> dict:
    raw_in = path
    path = os.path.abspath(_strip_win_prefix(path))
    if not os.path.exists(path):
        return {"error": "路径不存在"}

    attr = get_attrs(path)
    is_dir = _is_real_dir(path)
    info = {
        "path": path,
        "name": os.path.basename(path.rstrip("\\/")) or path,
        "is_dir": is_dir,
        "is_link": _is_reparse_point(path),
        "attr_value": attr & 0xFFFFFFFF,
        "attrs": attrs_labels(attr & 0xFFFFFFFF),
        "admin": is_admin(),
        "exists": True,
        "danger": dangerous_path_reason(path),
    }

    code, out = _run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            f"(Get-Acl -LiteralPath {_ps_lit(path)}).Owner",
        ],
        timeout=60,
    )
    info["owner"] = out.strip() if code == 0 else "读取失败"

    code, out = _run(["icacls", path], timeout=60)
    entries = acl_lines(path, out) if code == 0 else []
    info["acl"] = entries[:10]
    info["deny"] = [
        ln for ln in entries if "(DENY)" in ln.upper() or "(N)" in ln.upper()
    ]

    tag = reparse_tag(path)
    info["reparse_tag"] = tag
    if tag in CLOUD_TAGS:
        info["reparse_note"] = CLOUD_TAGS[tag]
        info["cloud"] = True
    elif tag in OTHER_TAGS:
        info["reparse_note"] = OTHER_TAGS[tag]
        info["cloud"] = False
    elif tag:
        info["reparse_note"] = f"未知重解析点 0x{tag:08X}"
        info["cloud"] = False
    else:
        info["reparse_note"] = ""
        info["cloud"] = False

    try:
        if is_dir:
            n = sum(1 for _ in os.scandir(path))
            info["size"] = f"目录，直接子项 {n} 个"
        else:
            info["size"] = _human(os.path.getsize(path))
    except OSError as exc:
        info["size"] = f"读不到（{exc.__class__.__name__}）"

    info["locks"] = who_locks(path)
    info["lock_note"] = ""
    if is_dir and not info["locks"]:
        info["lock_note"] = (
            "系统接口只能查单个文件的占用，文件夹本身查不出子文件被谁占着："
            "删不掉时请选目录里的具体文件再查，或先关掉可能占用它的程序"
        )

    home = os.path.expanduser("~")
    od = os.path.join(home, "OneDrive")
    info["in_onedrive"] = path.lower().startswith(od.lower())

    owner = info.get("owner", "")
    mine = owner.upper() == _current_user().upper()
    full = _has_full_control(path, mine=mine, admin=info["admin"])
    is_zip = path.lower().endswith(".zip")
    info["is_zip"] = is_zip
    if info["danger"]:
        verdict = f"{info['danger']}：这个路径不给做「修复权限 / 删除」，请选里面的具体文件或文件夹"
    elif is_zip:
        verdict = (
            "这是压缩包：资源管理器点开看到的是包内虚拟条目，灰图标、删不掉、报 0x80004005 都是它。"
            "右键「全部解压缩」后，再对解压出来的文件操作"
        )
    elif tag in CLOUD_TAGS:
        verdict = "OneDrive 云占位符：本地没有真数据，删不掉是同步引擎的问题，跟权限无关"
    elif attr & 0x4000:
        verdict = "EFS 加密文件：证书丢了就会打不开、删不掉，需要解密或找回证书"
    elif info["locks"]:
        names = "、".join(x["name"] for x in info["locks"])
        verdict = f"被 {names} 占着：先「结束占用进程」再删"
    elif not mine and not full:
        verdict = f"所有者是 {owner}，你也没有完全控制：这才是真的“没权限”，点「一键搞定」会自动提权"
    elif not full:
        verdict = "所有权是你的但没有完全控制：点「修复权限」补授权"
    else:
        verdict = "权限正常，没有锁 —— 图标上那些小角标是文件类型图标，不是锁"

    info["verdict"] = verdict
    info["mine"] = mine
    info["full"] = full
    return info


def _human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _current_user() -> str:
    return f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}"


def _owner_of(path: str) -> str:
    code, out = _run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            f"(Get-Acl -LiteralPath {_ps_lit(path)}).Owner",
        ],
        timeout=60,
    )
    return out.strip() if code == 0 else ""


_OWNER_RIGHTS = "OWNER RIGHTS"
_GROUP_HINTS = ("EVERYONE", "BUILTIN\\USERS", "AUTHENTICATED USERS", "INTERACTIVE")


def _strip_path_prefix(line: str, path: str) -> str:
    """icacls 把「路径 + 第一条 ACE」印在同一行，这里只裁掉路径前缀。

    旧版直接 `line.startswith(path)`：路径的大小写、尾部分隔符一变就裁不掉，
    于是「D:\\Everyone 备份\\a.txt」这种路径里的 Everyone 会被当成有效授权。
    """
    s = (line or "").strip()
    if not s:
        return ""
    probe = os.path.normcase(os.path.normpath(os.path.abspath(path)))
    if os.path.normcase(s[: len(probe)]) == probe:
        return s[len(probe) :].strip()
    return s


def acl_lines(path: str, out: str) -> list[str]:
    """把 icacls 输出拆成「纯 ACE」行（去掉路径前缀与成功提示）。"""
    lines = []
    for line in (out or "").splitlines():
        s = line.strip()
        if not s or s.startswith("Successfully") or s.startswith("已成功处理"):
            continue
        s = _strip_path_prefix(s, path)
        if s:
            lines.append(s)
    return lines


def _principal_hit(up: str, mine: bool = False, admin: bool = False) -> bool:
    """这条 ACE 是不是作用在当前账号（或它所在的常见组）身上。"""
    user = _current_user().upper()
    if user in up or any(g in up for g in _GROUP_HINTS):
        return True
    if admin and "BUILTIN\\ADMINISTRATORS" in up:
        return True
    return bool(mine) and _OWNER_RIGHTS in up


def _has_full_control(
    path: str, mine: bool = False, admin: bool | None = None
) -> bool:
    """当前账号是不是已经能完全控制它。

    NTFS 是「拒绝优先」；实测另外三个坑也一起修了：
    · icacls 首行把路径和第一条 ACE 印在一起，路径里带 Everyone / Interactive 会误命中；
    · (IO) 是「仅继承」，对目录/文件本身不生效，不能算授权；
    · (N) 是「无访问权限」，必须和 (DENY) 一样当成拒绝。
    """
    code, out = _run(["icacls", path], timeout=60)
    if code != 0:
        return False
    admin = is_admin() if admin is None else bool(admin)
    allow = False
    for s in acl_lines(path, out):
        up = s.upper()
        if "(IO)" in up:
            continue
        if not _principal_hit(up, mine=mine, admin=admin):
            continue
        if "(DENY)" in up or "(N)" in up:
            return False
        if "(F)" in s or "(M)" in s:
            allow = True
    return allow


def _takeown(path: str, is_dir: bool) -> tuple[bool, str]:
    """接管所有权。

    单个文件绝对不能带 /r：takeown /f file /r 会直接报
    「ERROR: The specified path is not a valid directory path.」并以 1 退出。
    """
    cmd = ["takeown", "/f", path]
    if is_dir:
        cmd += ["/r", "/d", "Y"]
    code, out = _run(cmd)
    if code == 0:
        return True, ""
    return False, (out.strip() or f"takeown 退出码 {code}")[:200]


def _icacls_fix(path: str, is_dir: bool, reset: bool = True) -> tuple[bool, str]:
    """补授权。

    单个文件绝对不能带 /T 和 (OI)(CI)：
    · 对文件加 /T 时 icacls 会递归扫描整个父目录，把下面所有同名文件的 ACL 一起改掉；
    · (OI)(CI) 只对目录（继承给子项）有意义，文件上写它等于没写。
    """
    user = _current_user()
    if reset:
        cmd = ["icacls", path, "/reset"]
        if is_dir:
            cmd += ["/T", "/C"]
        _run(cmd)
    cmd = [
        "icacls",
        path,
        "/grant",
        f"{user}:(OI)(CI)F" if is_dir else f"{user}:F",
    ]
    if is_dir:
        cmd += ["/T", "/C"]
    code, out = _run(cmd)
    if code == 0:
        return True, ""
    return False, (out.strip() or f"icacls 退出码 {code}")[:200]


def _verify_fixed(path: str, user: str) -> bool:
    """提权进程自己说成功不算数，回来重新读一次 ACL 才算。

    只把「所有者变成自己」当成修好是不够的：所有者是你、但 ACL 里还有 DENY 时
    照样删不掉。必须在本地同时验证完全控制。
    """
    if not os.path.exists(path):
        return True
    owner = _owner_of(path)
    if not owner or owner.upper() != user.upper():
        return False
    return _has_full_control(path, mine=True)


def _clear_bad_attrs(path: str, admin: bool) -> tuple[bool, str]:
    """去掉 只读 / 隐藏 / 系统 属性，返回 (是否成功, 说明)。"""
    attr = get_attrs(path) & 0xFFFFFFFF
    if attr == 0xFFFFFFFF:
        return False, "读不到属性"
    keep = attr & ~7
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.SetFileAttributesW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
    k32.SetFileAttributesW.restype = ctypes.c_int
    if k32.SetFileAttributesW(str(path), keep) != 0:
        return True, ""
    err = ctypes.get_last_error()
    try:
        note = f"失败：{ctypes.FormatError(err)}"
    except Exception:
        note = f"失败：错误码 {err}"
    if not admin:
        note += "（文件属主可能是 Administrators，需要提权）"
    return False, note


def fix_perms(path: str, allow_elevate: bool = True) -> dict:
    path = os.path.abspath(_strip_win_prefix(path))
    if not os.path.exists(path):
        return {"ok": False, "error": "路径不存在"}
    danger = dangerous_path_reason(path)
    if danger:
        return {
            "ok": False,
            "danger": True,
            "need_admin": False,
            "steps": [],
            "error": danger,
            "msg": danger,
        }
    is_dir = _is_real_dir(path)
    steps = []
    admin = is_admin()

    ok, note = _clear_bad_attrs(path, admin)
    step = {"step": "去只读 / 隐藏 / 系统属性", "ok": bool(ok), "note": note}
    if not ok and not admin:
        step["need_admin"] = True
    steps.append(step)

    owner = _owner_of(path)
    user = _current_user()
    mine = owner.upper() == user.upper()
    full = _has_full_control(path, mine=mine, admin=admin)

    if mine:
        steps.append({"step": "所有权：已经是你的，跳过 takeown", "ok": True})
    elif admin:
        ok, note = _takeown(path, is_dir)
        steps.append(
            {
                "step": "takeown 接管所有权" + ("（含子项）" if is_dir else ""),
                "ok": ok,
                "note": note,
            }
        )
        if ok:
            full = _has_full_control(path, mine=True, admin=admin)
    else:
        steps.append(
            {
                "step": "所有权在别人手里，需要管理员",
                "ok": False,
                "need_admin": True,
                "note": f"当前所有者：{owner or '未知'}",
            }
        )

    if full:
        steps.append({"step": f"权限：{user} 已有完全控制，跳过 icacls", "ok": True})
    elif admin:
        ok, note = _icacls_fix(path, is_dir)
        steps.append(
            {
                "step": f"授予 {user} 完全控制" + ("（含子项）" if is_dir else ""),
                "ok": ok,
                "note": note,
            }
        )
    else:
        steps.append(
            {
                "step": "当前账号没有完全控制，需要管理员",
                "ok": False,
                "need_admin": True,
                "note": "点一次「修复权限」会自动弹 UAC",
            }
        )

    need_admin = any(s.get("need_admin") for s in steps)
    result = {
        "ok": all(s["ok"] for s in steps),
        "steps": steps,
        "admin": admin,
        "need_admin": need_admin,
    }

    if need_admin and allow_elevate and not admin:
        elev = run_elevated("fix", path)
        result["elevated"] = elev
        if elev.get("ok") and _verify_fixed(path, user):
            for s in steps:
                if not s["ok"] and s.get("need_admin"):
                    s["ok"] = True
                    s["note"] = "已由提权进程完成，本地复检通过"
                    s.pop("need_admin", None)
            for msg in elev.get("msgs", []):
                steps.append({"step": "提权：" + msg, "ok": True})
        elif elev.get("ok"):
            steps.append(
                {
                    "step": "提权进程报告成功，但本地复检仍未通过",
                    "ok": False,
                    "note": "先「结束占用进程」再点一次，或换「以管理员执行」",
                }
            )
        else:
            steps.append(
                {
                    "step": "提权没成功",
                    "ok": False,
                    "note": elev.get("msg", ""),
                }
            )

    result["ok"] = all(s["ok"] for s in steps)
    result["need_admin"] = any(s.get("need_admin") for s in steps)
    if not result["ok"]:
        result["msg"] = "有步骤没成功"
    return result


_PROTECTED_PROCS = {
    "csrss.exe",
    "dwm.exe",
    "explorer.exe",
    "fontdrvhost.exe",
    "lsass.exe",
    "memory compression",
    "registry",
    "searchindexer.exe",
    "services.exe",
    "sihost.exe",
    "smss.exe",
    "svchost.exe",
    "system",
    "taskhostw.exe",
    "trustedinstaller.exe",
    "wininit.exe",
    "winlogon.exe",
}


def _self_pids() -> set[int]:
    pids = {os.getpid()}
    try:
        pids.add(os.getppid())
    except (AttributeError, OSError):
        pass
    return pids


def kill_locks(path: str) -> dict:
    path = os.path.abspath(_strip_win_prefix(path))
    danger = dangerous_path_reason(path)
    if danger:
        return {
            "ok": False,
            "danger": True,
            "killed": [],
            "msg": danger,
            "error": danger,
        }
    locks = who_locks(path)
    if not locks:
        return {"ok": True, "killed": [], "msg": "没有进程占用"}
    me = _self_pids()
    killed = []
    for item in locks:
        pid = int(item.get("pid") or 0)
        name = item.get("name") or ""
        exe = (item.get("exe") or "").strip()
        low = (exe or name).lower()
        if pid in me:
            killed.append(
                {
                    "pid": pid,
                    "name": name or exe,
                    "ok": False,
                    "skipped": True,
                    "note": "这是本程序自己，跳过（结束它 = 关掉清理台）",
                }
            )
            continue
        if pid <= 4 or item.get("app_type") in _RM_UNSAFE_TYPES:
            kind = _RM_UNSAFE_TYPES.get(int(item.get("app_type") or -1), "系统关键进程")
            killed.append(
                {
                    "pid": pid,
                    "name": name or exe,
                    "ok": False,
                    "skipped": True,
                    "note": f"{kind}，结束它会丢桌面甚至重启/蓝屏，已跳过",
                }
            )
            continue
        if exe and low in _PROTECTED_PROCS:
            killed.append(
                {
                    "pid": pid,
                    "name": exe,
                    "ok": False,
                    "skipped": True,
                    "note": "系统关键进程，不能结束；先关掉相关程序或换「提权删除」",
                }
            )
            continue
        if not exe and name and name.lower() in _PROTECTED_PROCS:
            killed.append(
                {
                    "pid": pid,
                    "name": name,
                    "ok": False,
                    "skipped": True,
                    "note": "疑似系统关键进程，已跳过",
                }
            )
            continue
        code, out = _run(["taskkill", "/PID", str(pid), "/F", "/T"], timeout=60)
        killed.append(
            {
                "pid": pid,
                "name": exe or name,
                "ok": code == 0,
                "note": "" if code == 0 else out.strip()[:120],
            }
        )
    real = [k for k in killed if not k.get("skipped")]
    ok = all(k["ok"] for k in real) if real else False
    msg = "没有可结束的占用进程（占用者都被保护）" if not real else ""
    return {"ok": ok, "killed": killed, "msg": msg}


class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wt.HWND),
        ("wFunc", wt.UINT),
        ("pFrom", wt.LPCWSTR),
        ("pTo", wt.LPCWSTR),
        ("fFlags", wt.USHORT),
        ("fAnyOperationsAborted", wt.BOOL),
        ("hNameMappings", wt.LPVOID),
        ("lpszProgressTitle", wt.LPCWSTR),
    ]


def _shell_delete(path: str, recycle: bool) -> tuple[int, bool]:
    FO_DELETE = 3
    flags = 0x0010 | 0x0004 | 0x0400
    if recycle:
        flags |= 0x0040
    op = _SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = str(path) + "\x00\x00"
    op.fFlags = flags
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return rc, bool(op.fAnyOperationsAborted)


def _chmod_write(p: str) -> None:
    try:
        os.chmod(_long_path(p), stat.S_IWRITE)
    except OSError:
        pass


def _rmtree_safe(target: str) -> None:
    """删一棵真目录，但绝不顺着里面的联接 / 符号链接跑出去。

    os.walk 只按 os.path.islink 剪枝，而目录联接在 Python 里 islink() 是 False，
    所以这里自己剪：遇到重解析点就地把链接摘掉，不递归、不碰目标目录。
    """
    for cur, dirs, files in os.walk(target, topdown=True):
        for name in files:
            _chmod_write(os.path.join(cur, name))
        links = [d for d in dirs if _is_reparse_point(os.path.join(cur, d))]
        for name in links:
            dirs.remove(name)
            try:
                os.rmdir(_long_path(os.path.join(cur, name)))
            except OSError:
                pass
    shutil.rmtree(target)


def _hard_delete(path: str) -> tuple[bool, str]:
    """纯 Python 删除，不再借道 cmd rd。

    旧版写的是 ["cmd", "/c", "rd", "/s", "/q", f'"{path}"']：手工包的那层双引号会被
    subprocess.list2cmdline 再转义一次，含空格的目录反而删不掉。
    另外三处按实测补上：
    · 目录联接（Junction）在 Python 里 islink() 是 False，rmtree 直接抛 OSError；
    · 目录型符号链接必须用 os.rmdir 摘链接，os.remove 会 PermissionError；
    · 两者都只能删链接本身，绝不跟着删目标目录里的东西。
    """
    target = _long_path(path)
    try:
        if os.path.isdir(path) and _is_reparse_point(path):
            os.rmdir(target)
            return True, ""
        if _is_real_dir(path):
            _rmtree_safe(target)
        else:
            _chmod_write(target)
            os.remove(target)
        return True, ""
    except OSError as exc:
        return False, f"{exc.__class__.__name__}: {exc}"


def delete_path(
    path: str, recycle: bool = True, allow_hard_fallback: bool = False
) -> dict:
    path = os.path.abspath(_strip_win_prefix(path))
    if not os.path.exists(path):
        return {"ok": True, "msg": "已经不存在了"}
    danger = dangerous_path_reason(path)
    if danger:
        return {
            "ok": False,
            "danger": True,
            "msg": danger,
            "error": danger,
            "log": [],
        }
    log = []
    use_recycle = bool(recycle) and not allow_hard_fallback

    if use_recycle:
        rc, aborted = _shell_delete(path, True)
        if rc == 0 and not aborted and not os.path.exists(path):
            return {"ok": True, "msg": "已移入回收站（可还原）", "log": log}
        log.append(f"资源管理器删除失败 rc={rc}" + ("（被取消）" if aborted else ""))
        if aborted:
            return {
                "ok": False,
                "msg": "已在系统对话框里取消，什么都没动",
                "log": log,
            }
        locks = who_locks(path)
        if locks:
            who = "、".join(
                f"{x['name'] or x.get('exe') or '未知进程'}(PID {x['pid']})"
                for x in locks
            )
            log.append("文件被占用，先结束占用再删")
            return {
                "ok": False,
                "msg": f"没能移进回收站：被这些进程占着：{who}",
                "locks": locks,
                "log": log,
            }
        if not is_admin():
            elev = run_elevated("delete", path, True)
            if elev.get("ok") and not os.path.exists(path):
                return {
                    "ok": True,
                    "msg": "提权后已移入回收站（可还原）",
                    "log": log + ["提权：" + m for m in elev.get("msgs", [])],
                }
            why = elev.get("msg") or "、".join(elev.get("msgs", [])[:2])
            log.append("提权走回收站没成功：" + str(why))
        if not allow_hard_fallback:
            return {
                "ok": False,
                "need_confirm": "hard",
                "msg": "回收站用不了（可能没有回收站 / 文件太大 / 在移动盘，或权限不够）",
                "log": log,
            }

    ok, note = _hard_delete(path)
    if ok and not os.path.exists(path):
        msg = "回收站不可用，已按你的确认永久删除" if use_recycle else "已永久删除"
        return {"ok": True, "msg": msg, "log": log + ([note] if note else [])}
    log.append("直接删失败：" + note.strip()[:200])

    if os.path.exists(path):
        tag = reparse_tag(path)
        if tag:
            _run(["fsutil", "reparsepoint", "delete", path])
            log.append(f"已摘掉重解析点 0x{tag:08X}")
            ok, note = _hard_delete(path)
            if ok and not os.path.exists(path):
                return {"ok": True, "msg": "摘掉云占位符后已删除", "log": log}
            log.append("摘点后仍失败：" + note.strip()[:160])

    locks = who_locks(path)
    if locks:
        who = "、".join(
            f"{x['name'] or x.get('exe') or '未知进程'}(PID {x['pid']})"
            for x in locks
        )
        if not is_admin():
            elev = run_elevated("delete", path, False)
            if elev.get("ok") and not os.path.exists(path):
                return {
                    "ok": True,
                    "msg": "提权后已删除（可能有进程还占着）",
                    "log": log + ["提权：" + m for m in elev.get("msgs", [])],
                }
        return {
            "ok": False,
            "msg": f"被这些进程占着：{who}",
            "locks": locks,
            "log": log,
        }

    if not is_admin():
        elev = run_elevated("delete", path, False)
        if elev.get("ok") and not os.path.exists(path):
            return {
                "ok": True,
                "msg": "提权后已删除",
                "log": log + ["提权：" + m for m in elev.get("msgs", [])],
            }
        log.append("提权删除失败：" + str(elev.get("msg", "")))

    return {"ok": False, "msg": "还是删不掉，见下方说明", "log": log}


def auto_fix(
    path: str,
    do_delete: bool = False,
    recycle: bool = True,
    hard_fallback: bool = False,
) -> dict:
    """一键：结束占用 → 去属性 → 接管所有权 → 授权 →（可选）删除。

    只有真的需要管理员时才弹一次 UAC，其余步骤本地直接做完。
    提权成功后会就地把「需要管理员」的失败步骤翻案，并把文件是否真的没了作为最终判据。
    """
    path = os.path.abspath(_strip_win_prefix(path))
    if not os.path.exists(path):
        return {"ok": True, "msg": "已经不存在了", "steps": []}
    steps = []
    danger = dangerous_path_reason(path)
    if danger:
        return {
            "ok": False,
            "danger": True,
            "msg": danger,
            "error": danger,
            "steps": [{"step": "高危路径拦截", "ok": False, "note": danger}],
        }

    locks = who_locks(path)
    if locks:
        r = kill_locks(path)
        for k in r.get("killed", []):
            steps.append(
                {
                    "step": ("跳过 " if k.get("skipped") else "结束 ")
                    + f"{k['name']} (PID {k['pid']})",
                    "ok": k["ok"],
                    "note": k.get("note", ""),
                }
            )
    else:
        steps.append({"step": "没有进程占用", "ok": True})

    fix = fix_perms(path, allow_elevate=False)
    steps.extend(fix.get("steps", []))
    need_admin = bool(fix.get("need_admin"))
    elevated_ok = False
    did_elevate = need_admin and not is_admin()

    if did_elevate:
        elev = run_elevated(
            "fixdelete" if do_delete else "fix",
            path,
            bool(recycle) and not hard_fallback,
        )
        elev_reported_ok = bool(elev.get("ok"))
        elevated_ok = elev_reported_ok and _verify_fixed(path, _current_user())
        for m in elev.get("msgs", []):
            steps.append({"step": "提权执行：" + m, "ok": True})
        if not elev_reported_ok:
            steps.append(
                {
                    "step": "提权失败",
                    "ok": False,
                    "note": elev.get("msg", ""),
                }
            )
        elif not elevated_ok:
            steps.append(
                {
                    "step": "提权进程报告成功，但本地复检没过",
                    "ok": False,
                    "note": "ACL 复检未通过：先「结束占用进程」再点一次，或换「以管理员执行」",
                }
            )
        else:
            for s in steps:
                if not s["ok"] and s.get("need_admin"):
                    s["ok"] = True
                    s["note"] = "已由提权进程完成，本地复检通过"
                    s.pop("need_admin", None)

    if did_elevate and not elevated_ok:
        msg = (
            "提权执行完但本地复检没过，已停下"
            if elev_reported_ok
            else "提权没成功，已停下（没有再弹第二次 UAC）"
        )
        if do_delete and os.path.exists(path):
            msg += "；文件还在"
        return {"ok": False, "msg": msg, "steps": steps}

    if do_delete:
        if did_elevate and elevated_ok:
            gone = not os.path.exists(path)
            return {
                "ok": gone,
                "msg": "已删除" if gone else "没删掉，看下方步骤",
                "steps": steps,
            }
        d = delete_path(path, recycle, allow_hard_fallback=hard_fallback)
        steps.append(
            {"step": "删除：" + d.get("msg", ""), "ok": bool(d.get("ok"))}
        )
        out = {
            "ok": bool(d.get("ok")),
            "msg": d.get("msg", ""),
            "steps": steps,
            "locks": d.get("locks", []),
        }
        if d.get("need_confirm"):
            out["need_confirm"] = d["need_confirm"]
        return out

    ok = all(s["ok"] for s in steps)
    return {
        "ok": ok,
        "msg": "已修好" if ok else "有步骤没成功",
        "steps": steps,
    }


_PS_TEMPLATE = r"""
param([string]$Action,[string]$Path,[string]$Out,[string]$TargetUser,[switch]$Recycle)
$ErrorActionPreference = 'Continue'
$r = @{ ok = $true; msgs = @() }
# 尾部的 \ 会让 takeown /f "D:\dir\" 变成 \" 转义，命令参数直接错位；盘符根保留
if ($Path.Length -gt 3) { $Path = $Path.TrimEnd('\') }
$isDir = $false
$isLink = $false
try {
  $item = Get-Item -LiteralPath $Path -Force
  $isDir = [bool]$item.PSIsContainer
  # 目录联接(Junction)/符号链接的 PSIsContainer 也是 True：
  # 只按目录处理会顺着链接把目标目录里的文件删掉，必须先认出重解析点。
  $isLink = (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)
} catch { $isDir = $false; $isLink = $false }
# 递归参数只给「真目录」：链接和单文件都不能带 /r、/T
$canRecurse = ($isDir -and -not $isLink)

function DoFix {
  # 授权对象必须是「发起操作的那个账号」，不是提权后拿到的管理员账号：
  # 标准用户 UAC 提权时 $env:USERNAME 会变成另一个管理员，授权对象就错位了。
  $u = if ($TargetUser) { $TargetUser } else { "$env:USERDOMAIN\$env:USERNAME" }

  # ---- 1) 先拿所有权 + 修 ACL ----
  # TrustedInstaller 属主或 DENY 权限时，先改属性一定失败，旧版还会因此把
  # $r.ok 置 false，连后面的删除都被跳过。顺序必须是 takeown → icacls → 属性。
  if ($canRecurse) { takeown /f "$Path" /r /d Y 2>&1 | Out-Null }
  else { takeown /f "$Path" 2>&1 | Out-Null }
  if ($LASTEXITCODE -eq 0) { $r.msgs += 'takeown 已接管所有权' }
  else { $r.ok = $false; $r.msgs += "takeown 返回 $LASTEXITCODE（没拿到所有权）" }

  icacls "$Path" /remove:d $u 2>&1 | Out-Null
  icacls "$Path" /remove:d 'Everyone' 2>&1 | Out-Null
  if ($canRecurse) {
    icacls "$Path" /reset /T /C 2>&1 | Out-Null
    icacls "$Path" /grant "${u}:(OI)(CI)F" /T /C 2>&1 | Out-Null
  } else {
    icacls "$Path" /reset /C 2>&1 | Out-Null
    icacls "$Path" /grant "${u}:F" /C 2>&1 | Out-Null
  }
  if ($LASTEXITCODE -eq 0) { $r.msgs += "已授予 $u 完全控制" }
  else { $r.ok = $false; $r.msgs += "icacls 返回 $LASTEXITCODE（授权失败）" }

  # ---- 2) 最后才去 只读/隐藏/系统 ----
  try {
    $a = [IO.File]::GetAttributes($Path)
    $keep = $a -band (-bnot ([IO.FileAttributes]::ReadOnly -bor [IO.FileAttributes]::System -bor [IO.FileAttributes]::Hidden))
    [IO.File]::SetAttributes($Path, $keep)
    $r.msgs += '已去掉 只读/隐藏/系统'
  } catch { $r.msgs += ('改属性失败（不影响删除）: ' + $_.Exception.Message) }
}

function RemoveLink {
  # 只摘链接本身：Remove-Item -Recurse 会顺着 Junction 删掉目标目录里的文件
  try {
    if ($isDir) { [IO.Directory]::Delete($Path, $false) }
    else { [IO.File]::Delete($Path) }
  } catch {
    $r.ok = $false; $r.msgs += ('摘链接失败: ' + $_.Exception.Message)
  }
  if (Test-Path -LiteralPath $Path) { $r.ok = $false; $r.msgs += '链接仍在，未删除' }
  else { $r.msgs += '已摘掉目录联接/符号链接（目标是别处的真实目录，未跟着删）' }
}

function DoDelete {
  if (-not (Test-Path -LiteralPath $Path)) { $r.msgs += '本来就不存在'; return }
  if ($isLink) { RemoveLink; return }
  try {
    if ($Recycle) {
      Add-Type -AssemblyName Microsoft.VisualBasic
      if ($isDir) {
        [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory($Path,'OnlyErrorDialogs','SendToRecycleBin')
      } else {
        [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile($Path,'OnlyErrorDialogs','SendToRecycleBin')
      }
      # 回收站删除不抛异常也可能没删掉，必须复查，绝不悄悄降级成永久删除
      if (Test-Path -LiteralPath $Path) { $r.ok = $false; $r.msgs += '回收站处理完文件仍在，未真正删除' }
      else { $r.msgs += '已移入回收站' }
    } else {
      if ($isDir) { Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop }
      else { Remove-Item -LiteralPath $Path -Force -ErrorAction Stop }
      if (Test-Path -LiteralPath $Path) { $r.ok = $false; $r.msgs += '永久删除后文件仍在' }
      else { $r.msgs += '已永久删除' }
    }
  } catch {
    $r.ok = $false
    $r.msgs += ('删除失败: ' + $_.Exception.Message)
  }
}

try {
  if ($Action -eq 'fix') { DoFix }
  elseif ($Action -eq 'delete') { DoDelete }
  elseif ($Action -eq 'fixdelete') { DoFix; if ($r.ok) { DoDelete } }
  else { $r.ok = $false; $r.msgs += "未知动作 $Action" }
} catch {
  $r.ok = $false
  $r.msgs += $_.Exception.Message
}
($r | ConvertTo-Json -Compress) | Set-Content -LiteralPath $Out -Encoding UTF8
"""


def run_elevated(
    action: str, path: str, recycle: bool = True, timeout: float = 45.0
) -> dict:
    """弹 UAC，用管理员身份跑一次 fix / delete / fixdelete。"""
    if action not in ("fix", "delete", "fixdelete"):
        return {"ok": False, "msg": f"未知动作：{action}"}
    if is_admin():
        return {"ok": False, "msg": "已经是管理员，直接点对应按钮即可"}
    path = os.path.abspath(_strip_win_prefix(path))
    danger = dangerous_path_reason(path)
    if danger:
        return {"ok": False, "danger": True, "msg": danger}
    user = _current_user()

    tmpdir = tempfile.gettempdir()
    token = f"deai_unlock_{os.getpid()}_{int(time.time() * 1000)}"
    ps1 = os.path.join(tmpdir, token + ".ps1")
    out = os.path.join(tmpdir, token + ".json")
    try:
        with open(ps1, "w", encoding="utf-8-sig", newline="\n") as f:
            f.write(_PS_TEMPLATE)
        args = [
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            ps1,
            "-Action",
            action,
            "-Path",
            path,
            "-Out",
            out,
            "-TargetUser",
            user,
        ]
        if recycle:
            args.append("-Recycle")
        cmdline = subprocess.list2cmdline(args)
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", "powershell.exe", cmdline, None, 0
        )
        if rc <= 32:
            return {"ok": False, "msg": f"提权被拒绝或失败（代码 {rc}）"}
        deadline = time.time() + timeout
        while time.time() < deadline:
            if os.path.isfile(out):
                try:
                    with open(out, "r", encoding="utf-8-sig") as f:
                        data = json.load(f)
                    return {
                        "ok": bool(data.get("ok")),
                        "msgs": data.get("msgs", []),
                    }
                except (OSError, ValueError):
                    pass
            time.sleep(0.4)
        return {"ok": False, "msg": "提权任务超时（可能还在等你点「是」）"}
    finally:
        for p in (ps1, out):
            try:
                if os.path.isfile(p):
                    os.remove(p)
            except OSError:
                pass


_HEAVY_DIRS = {
    "$Recycle.Bin",
    ".cache",
    ".git",
    ".gradle",
    ".venv",
    "AppData",
    "System Volume Information",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
    "site-packages",
    "venv",
}


def _search_roots() -> list[str]:
    home = os.path.expanduser("~")
    roots = [
        os.path.join(home, "Desktop"),
        os.path.join(home, "Documents"),
        os.path.join(home, "Downloads"),
        os.path.join(home, "OneDrive"),
        os.path.join(home, "Pictures"),
        os.path.join(home, "Videos"),
        os.path.join(home, "Music"),
    ]
    for drv in ("D:\\", "E:\\", "F:\\"):
        if os.path.isdir(drv):
            roots.append(drv)
    return [r for r in roots if os.path.isdir(r)]


def find_by_name(name: str, limit: int = 24, budget: float = 8.0) -> list[dict]:
    """浏览器拖拽拿不到真实路径，只能拿到文件名；这里按名字在常见目录里反查。"""
    name = os.path.basename((name or "").strip().strip('"').strip("'"))
    if not name or name in (".", ".."):
        return []

    hits = []
    deadline = time.time() + budget
    for root in _search_roots():
        base_depth = root.rstrip("\\/").count(os.sep)
        for cur, dirs, files in os.walk(root):
            if time.time() > deadline or len(hits) >= limit:
                return hits
            depth = cur.count(os.sep) - base_depth
            if depth >= 4:
                dirs[:] = []
            dirs[:] = [d for d in dirs if d not in _HEAVY_DIRS]
            if name in files or name in dirs:
                p = os.path.join(cur, name)
                try:
                    st = os.stat(p)
                    hits.append(
                        {
                            "path": p,
                            "is_dir": os.path.isdir(p),
                            "size": st.st_size,
                            "mtime": time.strftime(
                                "%Y-%m-%d %H:%M", time.localtime(st.st_mtime)
                            ),
                        }
                    )
                except OSError:
                    continue
                if len(hits) >= limit:
                    return hits
    return hits


def pick_file_native(initial_dir: str = "") -> str:
    """用系统对话框挑一个文件，返回完整路径（空串表示取消）。"""
    import uuid

    tmp = os.path.join(tempfile.gettempdir(), f"deai_pick_{uuid.uuid4().hex}.txt")
    init = initial_dir.replace('"', "") if initial_dir else os.path.expanduser("~")
    ps = f"""
Add-Type -AssemblyName System.Windows.Forms | Out-Null
Add-Type -AssemblyName System.Drawing | Out-Null
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.FormBorderStyle = 'None'
$owner.StartPosition = 'CenterScreen'
$owner.Size = New-Object System.Drawing.Size(1,1)
$owner.Opacity = 0
$owner.Show()
$dlg = New-Object System.Windows.Forms.OpenFileDialog
$dlg.Title = '选一个要处理的文件'
$dlg.InitialDirectory = '{init.replace("'", "''")!s}'
$dlg.Filter = '所有文件|*.*'
if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {{
  [IO.File]::WriteAllText('{tmp.replace("'", "''")!s}', $dlg.FileName, (New-Object System.Text.UTF8Encoding($false)))
}}
$owner.Close()
"""
    try:
        subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-STA",
                "-WindowStyle",
                "Hidden",
                "-Command",
                ps,
            ],
            creationflags=CREATE_NO_WINDOW,
            timeout=300,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return ""
    result = ""
    if os.path.isfile(tmp):
        try:
            with open(tmp, "r", encoding="utf-8-sig") as f:
                result = f.read().strip()
        except OSError:
            result = ""
        try:
            os.remove(tmp)
        except OSError:
            pass
    return result


def _shred_single_file(fpath: str, passes: int) -> tuple[bool, int, str]:
    """对单个真实文件执行多遍覆写 + 截断 + 随机改名 + 删除，防数据恢复。"""
    lp = _long_path(fpath)
    try:
        if _is_reparse_point(fpath):
            os.unlink(lp)
            return True, 0, "已移除符号链接（未跟随目标）"
        _chmod_write(lp)
        size = os.path.getsize(lp)
        chunk_size = 1024 * 1024
        if size > 0:
            with open(lp, "r+b", buffering=0) as fh:
                for p_idx in range(passes):
                    fh.seek(0)
                    rem = size
                    use_zero = p_idx == passes - 1
                    while rem > 0:
                        n = min(chunk_size, rem)
                        fh.write(b"\x00" * n if use_zero else os.urandom(n))
                        rem -= n
                    fh.flush()
                    os.fsync(fh.fileno())
                fh.seek(0)
                fh.truncate(0)
                fh.flush()
                os.fsync(fh.fileno())
        parent = os.path.dirname(fpath)
        rand_name = os.path.join(parent, f".pt_shred_{os.urandom(8).hex()}.tmp")
        target_unlink = lp
        try:
            os.replace(lp, _long_path(rand_name))
            target_unlink = _long_path(rand_name)
        except OSError:
            pass
        os.unlink(target_unlink)
        return True, size, ""
    except OSError as e:
        return False, 0, str(e)


def shred_path(path: str, passes: int = 3) -> dict:
    """安全粉碎文件或文件夹：多遍随机/零字节覆写 + 随机改名抹除文件名痕迹 + 删除。

    严格遵守 dangerous_path_reason 护栏，拒绝任何系统目录、盘符根与重解析点/云占位符。
    """
    raw = (path or "").strip().strip('"').strip()
    passes = max(1, min(7, int(passes or 3)))
    log: list[str] = []
    reason = dangerous_path_reason(raw)
    if reason:
        return {
            "ok": False,
            "path": raw,
            "files_shredded": 0,
            "bytes_shredded": 0,
            "passes": passes,
            "log": [f"已拒绝安全粉碎：{reason}"],
        }
    if not raw or not os.path.lexists(_long_path(raw)):
        return {
            "ok": False,
            "path": raw,
            "files_shredded": 0,
            "bytes_shredded": 0,
            "passes": passes,
            "log": ["路径不存在或已被删除"],
        }
    if _is_reparse_point(raw):
        return {
            "ok": False,
            "path": raw,
            "files_shredded": 0,
            "bytes_shredded": 0,
            "passes": passes,
            "log": ["目标是符号链接 / 联接点 / 云占位符，安全粉碎不支持（请改用普通删除）"],
        }

    files_ok = 0
    bytes_total = 0
    failed = 0

    if os.path.isfile(_long_path(raw)):
        ok, sz, err = _shred_single_file(raw, passes)
        if ok:
            files_ok = 1
            bytes_total = sz
            log.append(f"已安全粉碎文件（{passes} 遍覆写，{_human(sz)}），并抹除文件名痕迹")
        else:
            failed = 1
            log.append(f"粉碎失败：{err}")
    elif _is_real_dir(raw):
        # 收集内部真实文件（不跟随子联接点），自底向上销毁
        for root, dirs, files in os.walk(raw, topdown=True, followlinks=False):
            links = [d for d in dirs if _is_reparse_point(os.path.join(root, d))]
            for lnk in links:
                dirs.remove(lnk)
                try:
                    os.rmdir(_long_path(os.path.join(root, lnk)))
                    log.append(f"已移除目录联接点：{lnk}")
                except OSError as e:
                    failed += 1
                    log.append(f"联接点移除失败 {lnk}：{e}")
            for fn in files:
                fp = os.path.join(root, fn)
                ok, sz, err = _shred_single_file(fp, passes)
                if ok:
                    files_ok += 1
                    bytes_total += sz
                else:
                    failed += 1
                    log.append(f"文件粉碎失败 {fn}：{err}")
        # 自底向上删除空目录并随机改名清理
        for root, dirs, _files in os.walk(raw, topdown=False, followlinks=False):
            for d in dirs:
                dp = os.path.join(root, d)
                try:
                    _chmod_write(_long_path(dp))
                    os.rmdir(_long_path(dp))
                except OSError:
                    pass
        try:
            _chmod_write(_long_path(raw))
            parent = os.path.dirname(raw.rstrip("\\/"))
            rand_dir = os.path.join(parent, f".pt_shred_dir_{os.urandom(6).hex()}")
            rm_target = _long_path(raw)
            try:
                os.replace(rm_target, _long_path(rand_dir))
                rm_target = _long_path(rand_dir)
            except OSError:
                pass
            os.rmdir(rm_target)
            log.insert(0, f"已安全粉碎目录内 {files_ok} 个文件（{passes} 遍覆写，共 {_human(bytes_total)}）并销毁目录")
        except OSError as e:
            failed += 1
            log.append(f"空目录移除失败：{e}")
    else:
        return {
            "ok": False,
            "path": raw,
            "files_shredded": 0,
            "bytes_shredded": 0,
            "passes": passes,
            "log": ["不支持的特殊路径类型"],
        }

    gone = not os.path.lexists(_long_path(raw))
    return {
        "ok": gone and failed == 0,
        "path": raw,
        "files_shredded": files_ok,
        "bytes_shredded": bytes_total,
        "passes": passes,
        "log": log,
    }
