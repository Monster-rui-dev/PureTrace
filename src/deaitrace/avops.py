"""
音视频痕迹检测与深度净化模块（纯标准库驱动本地 FFmpeg）。

支持两档清理模式：
  · remux（无损清元数据重封装）：不重编码音视频流，秒级剥离容器/流元数据、章节、
    编码器指纹与部分封装标识；遇到 iPhone MOV 时间码轨道（tmcd）或 MP3 内嵌封面冲突时
    自动回退仅映射音视频主轨。
  · reencode（深度去指纹/抗隐写重编码）：视频侧施加轻度微裁重采样与色彩微扰，
    音频侧施加人耳无感高低通与微幅增益微扰，并彻底重建干净容器。

全部子进程调用均启用 CREATE_NO_WINDOW（Windows 下零黑框闪动）。
"""
from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess
import tempfile
from typing import Any

from . import custom

AV_VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
AV_AUDIO_EXT = {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac"}
AV_EXT = AV_VIDEO_EXT | AV_AUDIO_EXT

_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_FFMPEG_EXE = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
_FFPROBE_EXE = "ffprobe.exe" if os.name == "nt" else "ffprobe"

_SCAN_MAX_DEPTH = 3
_SCAN_SKIP_DIRS = {
    "node_modules",
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "site-packages",
    "$recycle.bin",
    "system volume information",
}
_RAW_SCAN_CHUNK = 128 * 1024  # 128 KB head + 128 KB tail

_C2PA_SIGNATURES: list[tuple[str, re.Pattern[bytes]]] = [
    ("jumb", re.compile(rb"(?<![a-z])jumb")),
    ("c2pa", re.compile(rb"(?<![a-z])c2pa")),
    ("trainedAlgorithmicMedia", re.compile(rb"trainedalgorithmicmedia")),
]

_AI_TOOL_SIGNATURES: list[tuple[str, re.Pattern[bytes]]] = [
    ("sora", re.compile(rb"(?<![a-z])sora")),
    ("runway", re.compile(rb"(?<![a-z])runway")),
    ("kling", re.compile(rb"(?<![a-z])kling")),
    ("keling", re.compile(rb"(?<![a-z])keling")),
    ("jimeng", re.compile(rb"(?<![a-z])jimeng")),
    ("doubao", re.compile(rb"(?<![a-z])doubao")),
    ("suno", re.compile(rb"(?<![a-z])suno")),
    # udio 容易误伤 audio / studio，必须要求两侧非英文字母
    ("udio", re.compile(rb"(?<![a-z])udio(?![a-z])")),
    ("cosyvoice", re.compile(rb"(?<![a-z])cosyvoice")),
    ("elevenlabs", re.compile(rb"(?<![a-z])elevenlabs")),
]

_EDITOR_TOOL_SIGNATURES: list[tuple[str, re.Pattern[bytes]]] = [
    ("lavf", re.compile(rb"(?<![a-z])lavf(?![a-z])")),
    ("capcut", re.compile(rb"(?<![a-z])capcut")),
    ("jianying", re.compile(rb"(?<![a-z])jianying")),
    ("adobe", re.compile(rb"(?<![a-z])adobe")),
    ("apple", re.compile(rb"(?<![a-z])apple(?![a-z])")),
    ("iphone", re.compile(rb"(?<![a-z])iphone")),
]

# MP4/MOV 等容器的纯结构性默认字段（不作为隐私或 AI 痕迹告警）
_STRUCTURAL_META_KEYS = {
    "major_brand",
    "minor_version",
    "compatible_brands",
    "vendor_id",
}
_GENERIC_HANDLER_NAMES = {
    "videohandler",
    "soundhandler",
    "audiohandler",
    "subtitlehandler",
    "datahandler",
    "core media data handler",
    "",
}
_DESCRIPTIVE_META_KEYS = {
    "title",
    "artist",
    "author",
    "album",
    "album_artist",
    "comment",
    "description",
    "synopsis",
    "copyright",
    "composer",
    "publisher",
    "lyrics",
    "genre",
    "encoded_by",
    "show",
    "network",
    "performer",
    "grouping",
}
_TIMESTAMP_META_KEYS = {"creation_time", "date", "year", "timecode"}
_ENCODER_META_KEYS = {
    "encoder",
    "writing_application",
    "writing_library",
    "software",
    "encoding_tool",
    "muxingapp",
    "writingapp",
}
_DEVICE_META_KEYS = {"make", "model", "manufacturer", "location", "location-eng"}

_INPUT_RE = re.compile(r"^Input #0,\s*(.+?),\s*from\s+'")
_DURATION_RE = re.compile(r"Duration:\s*([0-9:.]+|N/A)")
_STREAM_RE = re.compile(
    r"^\s+Stream #(\d+:\d+)[^:]*:\s*(Video|Audio|Subtitle|Data):\s*(.*)$"
)
_RES_RE = re.compile(r"(?:\s|,)(\d{2,5})x(\d{2,5})(?:\s|,|\[|$)")
_FPS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:fps|tbr)\b")
_HZ_RE = re.compile(r"(\d+)\s*Hz\b")
_META_KV_RE = re.compile(r"^(\s+)([^:\r\n]+?)\s*:\s*(.*)$")
_META_CONT_RE = re.compile(r"^(\s+):\s*(.*)$")


def _run_subprocess(
    cmd: list[str], *, timeout: int = 120
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=_SUBPROCESS_FLAGS,
    )


def _resolve_ffmpeg_candidate(raw: str) -> str:
    """将用户输入的文件或目录路径解析为存在的 ffmpeg 可执行文件绝对路径。"""
    s = (raw or "").strip().strip('"').strip("'").strip()
    if not s:
        return ""
    expanded = os.path.expandvars(os.path.expanduser(s))
    p = pathlib.Path(expanded)
    if p.is_file():
        return str(p.resolve())
    if p.is_dir():
        for rel in (_FFMPEG_EXE, os.path.join("bin", _FFMPEG_EXE)):
            cand = p / rel
            if cand.is_file():
                return str(cand.resolve())
    return ""


def _known_tool_roots() -> list[str]:
    roots = [
                        r"C:\ffmpeg",
        r"C:\Program Files\ffmpeg",
    ]
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        roots.append(os.path.join(local_app, "PureTrace", "bin"))
    return roots


def _bounded_scan_ffmpeg() -> str:
    """在常见 Windows 工具目录中执行有界浅层扫描（最大深度 3，通常 <50ms）。"""
    target_lower = _FFMPEG_EXE.lower()
    candidates: list[tuple[int, int, int, int, str]] = []

    for root_idx, root in enumerate(_known_tool_roots()):
        if not os.path.isdir(root):
            continue
        queue: list[tuple[str, int]] = [(root, 0)]
        while queue:
            cur_dir, depth = queue.pop(0)
            try:
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        name_low = entry.name.lower()
                        try:
                            if entry.is_file(follow_symlinks=False):
                                if name_low == target_lower:
                                    try:
                                        size = entry.stat(follow_symlinks=False).st_size
                                    except OSError:
                                        size = 0
                                    path_low = entry.path.lower()
                                    is_audio_only = (
                                        1
                                        if ("ffmpeg-audio" in path_low or "audio-only" in path_low)
                                        else 0
                                    )
                                    # 完整版 FFmpeg 通常远大于精简音频版（>15MB vs ~3MB）
                                    candidates.append(
                                        (is_audio_only, -size, root_idx, depth, entry.path)
                                    )
                            elif (
                                depth < _SCAN_MAX_DEPTH
                                and name_low not in _SCAN_SKIP_DIRS
                                and entry.is_dir(follow_symlinks=False)
                            ):
                                queue.append((entry.path, depth + 1))
                        except OSError:
                            continue
            except OSError:
                continue

    if not candidates:
        return ""
    candidates.sort()
    return os.path.abspath(candidates[0][4])


def find_ffmpeg(custom_path: str = "") -> str:
    """按优先级定位本机可用的 ffmpeg 可执行文件，找不到返回空字符串。"""
    # 1. 显式传入路径
    cand = _resolve_ffmpeg_candidate(custom_path)
    if cand:
        return cand

    # 2. settings.json 持久化路径
    saved = str(custom.load_settings().get("ffmpeg_path") or "").strip()
    cand = _resolve_ffmpeg_candidate(saved)
    if cand:
        return cand

    # 3. 系统 PATH
    which_hit = shutil.which("ffmpeg")
    if which_hit and os.path.isfile(which_hit):
        return os.path.abspath(which_hit)

    # 4. 常见本地工具目录快速有界扫描
    return _bounded_scan_ffmpeg()


def _find_ffprobe(ffmpeg_path: str) -> str:
    if not ffmpeg_path:
        return ""
    sibling = os.path.join(os.path.dirname(os.path.abspath(ffmpeg_path)), _FFPROBE_EXE)
    return sibling if os.path.isfile(sibling) else ""


def _probe_ffmpeg_version(path: str) -> tuple[bool, str]:
    if not path or not os.path.isfile(path):
        return False, ""
    try:
        proc = _run_subprocess([path, "-version"], timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False, ""
    if proc.returncode != 0:
        return False, ""
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if line:
            return True, line
    return True, "ffmpeg"


def get_ffmpeg_status(custom_path: str = "") -> dict[str, Any]:
    """检测 FFmpeg 可用状态、路径与版本号。"""
    path = find_ffmpeg(custom_path)
    if not path:
        return {"available": False, "path": "", "version": ""}
    ok, version = _probe_ffmpeg_version(path)
    if not ok:
        return {"available": False, "path": path, "version": ""}
    return {"available": True, "path": path, "version": version}


def save_ffmpeg_path(path: str) -> dict[str, Any]:
    """校验并保存用户指定的 FFmpeg 路径到 settings.json，返回最新状态。"""
    resolved = _resolve_ffmpeg_candidate(path)
    if not resolved:
        return {
            "available": False,
            "path": (path or "").strip(),
            "version": "",
            "error": "未找到有效的 ffmpeg 可执行文件",
        }
    ok, version = _probe_ffmpeg_version(resolved)
    if not ok:
        return {
            "available": False,
            "path": resolved,
            "version": "",
            "error": "目标文件无法正常执行 ffmpeg -version",
        }
    settings = custom.load_settings()
    settings["ffmpeg_path"] = resolved
    custom.save_settings(settings)
    return {"available": True, "path": resolved, "version": version}


def _read_head_tail(path: str, chunk: int = _RAW_SCAN_CHUNK) -> bytes:
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size <= chunk * 2:
            return f.read()
        head = f.read(chunk)
        f.seek(max(0, size - chunk))
        tail = f.read(chunk)
    return head + b"\n" + tail


def _scan_raw_signatures(buf: bytes) -> tuple[list[str], list[str], list[str]]:
    low = buf.lower()
    c2pa_hits = [name for name, rx in _C2PA_SIGNATURES if rx.search(low)]
    ai_hits = [name for name, rx in _AI_TOOL_SIGNATURES if rx.search(low)]
    editor_hits = [name for name, rx in _EDITOR_TOOL_SIGNATURES if rx.search(low)]
    return c2pa_hits, ai_hits, editor_hits


def _parse_duration_sec(dur: str) -> float:
    if not dur or dur == "N/A":
        return 0.0
    parts = dur.split(":")
    try:
        if len(parts) == 3:
            return round(int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2]), 3)
        if len(parts) == 2:
            return round(int(parts[0]) * 60 + float(parts[1]), 3)
        return round(float(dur), 3)
    except ValueError:
        return 0.0


def _parse_stream_details(stype: str, index: str, details: str) -> dict[str, Any]:
    tokens = [t.strip() for t in details.split(",") if t.strip()]
    codec_part = tokens[0] if tokens else ""
    codec = codec_part.split()[0] if codec_part else ""
    info: dict[str, Any] = {
        "index": index,
        "type": stype.lower(),
        "codec": codec,
        "raw": details.strip(),
        "metadata": {},
    }
    if stype == "Video":
        info["attached_pic"] = "attached pic" in details.lower()
        m_res = _RES_RE.search(details)
        if m_res:
            w, h = int(m_res.group(1)), int(m_res.group(2))
            info["width"] = w
            info["height"] = h
            info["resolution"] = f"{w}x{h}"
        else:
            info["width"] = 0
            info["height"] = 0
            info["resolution"] = ""
        m_fps = _FPS_RE.search(details)
        if m_fps:
            fps_val = float(m_fps.group(1))
            info["fps"] = int(fps_val) if fps_val.is_integer() else round(fps_val, 2)
        else:
            info["fps"] = 0
    elif stype == "Audio":
        m_hz = _HZ_RE.search(details)
        info["sample_rate"] = int(m_hz.group(1)) if m_hz else 0
        channels = ""
        for idx_tok, tok in enumerate(tokens):
            if "Hz" in tok and idx_tok + 1 < len(tokens):
                channels = tokens[idx_tok + 1]
                break
        info["channels"] = channels
    elif stype == "Data":
        if codec.lower() == "none":
            m_tag = re.search(r"\(([A-Za-z0-9_]+)\s*/", details)
            if m_tag:
                info["codec"] = m_tag.group(1)
    return info


def _parse_ffmpeg_inspect(stderr: str) -> dict[str, Any]:
    container_format = ""
    duration_str = ""
    container_meta: dict[str, str] = {}
    streams: list[dict[str, Any]] = []
    has_chapters = False

    section = "none"
    meta_indent = 0
    last_key = ""
    current_stream: dict[str, Any] | None = None

    for raw_line in (stderr or "").splitlines():
        line = raw_line.rstrip("\r\n")
        stripped = line.strip()
        if not stripped:
            continue

        m_in = _INPUT_RE.match(line)
        if m_in:
            container_format = m_in.group(1).strip()
            section = "none"
            current_stream = None
            continue

        m_dur = _DURATION_RE.search(line)
        if line.startswith("  Duration:") and m_dur:
            duration_str = m_dur.group(1)
            section = "none"
            continue

        if re.match(r"^\s{2}Chapters:\s*$", line) or re.match(r"^\s{4}Chapter #", line):
            has_chapters = True
            section = "chapter"
            continue

        m_st = _STREAM_RE.match(line)
        if m_st:
            st = _parse_stream_details(m_st.group(2), m_st.group(1), m_st.group(3))
            streams.append(st)
            current_stream = st
            section = "none"
            last_key = ""
            continue

        if stripped == "Metadata:":
            indent = len(line) - len(line.lstrip(" "))
            if current_stream is not None and indent >= 4:
                section = "stream_meta"
                meta_indent = indent
            elif section != "chapter":
                section = "container_meta"
                meta_indent = indent
            last_key = ""
            continue

        if section in ("container_meta", "stream_meta"):
            indent = len(line) - len(line.lstrip(" "))
            if indent <= meta_indent:
                section = "none"
                last_key = ""
                continue

            target = (
                container_meta
                if section == "container_meta"
                else (current_stream["metadata"] if current_stream is not None else container_meta)
            )
            m_cont = _META_CONT_RE.match(line)
            if m_cont and last_key and last_key in target:
                target[last_key] = target[last_key] + "\n" + m_cont.group(2).strip()
                continue
            m_kv = _META_KV_RE.match(line)
            if m_kv:
                key = m_kv.group(2).strip()
                val = m_kv.group(3).strip()
                if key:
                    target[key] = val
                    last_key = key

    return {
        "format": container_format,
        "duration": duration_str,
        "duration_sec": _parse_duration_sec(duration_str),
        "container_meta": container_meta,
        "streams": streams,
        "has_chapters": has_chapters,
    }


def _describe_meta_finding(key: str, val: str, prefix: str = "") -> str | None:
    k_low = key.strip().lower()
    v_str = (val or "").strip()
    if not k_low or not v_str:
        return None
    if k_low in _STRUCTURAL_META_KEYS:
        return None
    if k_low == "handler_name":
        if v_str.lower() in _GENERIC_HANDLER_NAMES:
            return None
        return f"{prefix}流处理器标记 handler_name = {v_str}"
    if k_low in _ENCODER_META_KEYS:
        return f"{prefix}编码/封装器指纹 {key} = {v_str}"
    if k_low in _TIMESTAMP_META_KEYS:
        return f"{prefix}时间戳元数据 {key} = {v_str}"
    if (
        k_low in _DEVICE_META_KEYS
        or k_low.startswith(("com.apple.", "com.android.", "com.xiaomi.", "com.huawei.", "com.google."))
    ):
        return f"{prefix}设备/定位元数据 {key} = {v_str}"
    if k_low in _DESCRIPTIVE_META_KEYS:
        return f"{prefix}描述元数据 {key} = {v_str}"
    return f"{prefix}容器元数据 {key} = {v_str}"


def inspect_media(path: str, ffmpeg_path: str = "") -> dict[str, Any]:
    """检测音视频文件的元数据、流信息、C2PA 凭证与 AI/剪辑工具字节指纹。"""
    if not os.path.isfile(path):
        raise FileNotFoundError(f"找不到音视频文件: {path}")

    ext = os.path.splitext(path)[1].lower()
    size_bytes = os.path.getsize(path)
    ff = find_ffmpeg(ffmpeg_path)

    parsed: dict[str, Any] = {
        "format": "",
        "duration": "",
        "duration_sec": 0.0,
        "container_meta": {},
        "streams": [],
        "has_chapters": False,
    }
    if ff:
        try:
            proc = _run_subprocess([ff, "-hide_banner", "-i", path], timeout=30)
            parsed = _parse_ffmpeg_inspect(proc.stderr or "")
        except (OSError, subprocess.SubprocessError):
            pass

    streams: list[dict[str, Any]] = parsed["streams"]
    has_real_video = any(
        s["type"] == "video" and not s.get("attached_pic", False) for s in streams
    )
    if streams:
        is_video = has_real_video
    else:
        is_video = ext in AV_VIDEO_EXT

    # 合并容器元数据与关键流元数据，供前端与调用方统一读取
    metadata: dict[str, str] = dict(parsed["container_meta"])
    findings: list[str] = []

    def _add_finding(msg: str | None) -> None:
        if msg and msg not in findings:
            findings.append(msg)

    # 1. 容器元数据检测
    for k, v in parsed["container_meta"].items():
        _add_finding(_describe_meta_finding(k, v))

    # 2. 流元数据 & 特殊轨道检测
    for st in streams:
        st_meta = st.get("metadata") or {}
        for k, v in st_meta.items():
            if k not in metadata:
                metadata[k] = v
            _add_finding(_describe_meta_finding(k, v))
        if st["type"] == "data" and st.get("codec"):
            _add_finding(f"包含附加数据/时间码轨道 ({st['codec']})")
        if st["type"] == "video" and st.get("attached_pic"):
            _add_finding("包含内嵌封面图像流 (attached pic)")

    if parsed["has_chapters"]:
        _add_finding("包含章节元数据 (Chapters)")

    # 3. 原始文件首尾 128KB 字节扫描（C2PA / AI 工具 / 剪辑封装特征）
    try:
        raw_probe = _read_head_tail(path)
        c2pa_hits, ai_hits, editor_hits = _scan_raw_signatures(raw_probe)
    except OSError:
        c2pa_hits, ai_hits, editor_hits = [], [], []

    if c2pa_hits:
        _add_finding("检测到 C2PA / AI 来源凭证标记: " + ", ".join(c2pa_hits))
    if ai_hits:
        _add_finding("检测到 AI 音视频工具指纹: " + ", ".join(ai_hits))
    if editor_hits:
        _add_finding("检测到封装/设备/剪辑工具特征: " + ", ".join(editor_hits))

    return {
        "file": path,
        "size_bytes": size_bytes,
        "is_video": is_video,
        "duration": parsed["duration"],
        "duration_sec": parsed["duration_sec"],
        "format": parsed["format"],
        "streams": streams,
        "metadata": metadata,
        "findings": findings,
        "clean": len(findings) == 0,
        "ffmpeg_available": bool(ff),
    }


def _video_dimensions(streams: list[dict[str, Any]]) -> tuple[int, int]:
    for st in streams:
        if st.get("type") == "video" and not st.get("attached_pic", False):
            return int(st.get("width") or 0), int(st.get("height") or 0)
    return 0, 0


def _audio_codec_args(dst_ext: str) -> list[str]:
    if dst_ext == ".mp3":
        return ["-c:a", "libmp3lame", "-q:a", "2", "-write_xing", "0", "-id3v2_version", "0"]
    if dst_ext == ".wav":
        return ["-c:a", "pcm_s16le"]
    if dst_ext == ".flac":
        return ["-c:a", "flac"]
    if dst_ext == ".m4a":
        return ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
    if dst_ext == ".ogg":
        return ["-c:a", "libvorbis", "-q:a", "5"]
    if dst_ext == ".aac":
        return ["-c:a", "aac", "-b:a", "192k"]
    return ["-c:a", "aac", "-b:a", "192k"]


def _build_remux_cmd(
    ff: str,
    src: str,
    out_path: str,
    *,
    dst_ext: str,
    is_video: bool,
    strip_audio: bool,
    safe_map: bool = False,
) -> list[str]:
    cmd = [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", src]
    if safe_map:
        if is_video:
            cmd += ["-map", "0:v?"]
            if not strip_audio:
                cmd += ["-map", "0:a?"]
        else:
            cmd += ["-map", "0:a"]
    else:
        cmd += ["-map", "0"]

    cmd += [
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-fflags",
        "+bitexact",
        "-flags:v",
        "+bitexact",
        "-flags:a",
        "+bitexact",
    ]
    if strip_audio and is_video:
        cmd.append("-an")
    cmd += ["-c", "copy"]
    if dst_ext in (".mp4", ".mov", ".m4v", ".m4a"):
        cmd += ["-movflags", "+faststart"]
    elif dst_ext == ".mp3":
        cmd += ["-write_xing", "0", "-id3v2_version", "0"]
    cmd.append(out_path)
    return cmd


def _build_reencode_cmd(
    ff: str,
    src: str,
    out_path: str,
    *,
    dst_ext: str,
    is_video: bool,
    has_audio: bool,
    strip_audio: bool,
    video_crf: int,
    audio_perturb: bool,
    width: int,
    height: int,
) -> list[str]:
    crf = max(0, min(51, int(video_crf)))
    cmd = [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", src]

    if is_video:
        cmd += ["-map", "0:v:0"]
        keep_audio = has_audio and not strip_audio
        if keep_audio:
            cmd += ["-map", "0:a?"]

        if width >= 128 and height >= 128:
            vf = (
                "crop=iw-4:ih-4,scale=iw+4:ih+4:flags=lanczos,setsar=1,"
                "scale=trunc(iw/2)*2:trunc(ih/2)*2,"
                "eq=brightness=0.004:contrast=1.008:saturation=1.01"
            )
        else:
            vf = (
                "scale=trunc(iw/2)*2:trunc(ih/2)*2,"
                "eq=brightness=0.004:contrast=1.008:saturation=1.01"
            )
        cmd += ["-vf", vf]

        if dst_ext == ".webm":
            cmd += ["-c:v", "libvpx-vp9", "-crf", str(crf), "-b:v", "0", "-pix_fmt", "yuv420p"]
        else:
            cmd += ["-c:v", "libx264", "-crf", str(crf), "-preset", "medium", "-pix_fmt", "yuv420p"]

        if not keep_audio:
            cmd.append("-an")
        else:
            if audio_perturb:
                cmd += ["-af", "highpass=f=22,lowpass=f=18500,volume=0.995"]
            if dst_ext == ".webm":
                cmd += ["-c:a", "libopus", "-b:a", "128k"]
            elif dst_ext == ".avi":
                cmd += ["-c:a", "libmp3lame", "-b:a", "192k"]
            else:
                cmd += ["-c:a", "aac", "-b:a", "192k"]

        cmd += [
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-fflags",
            "+bitexact",
            "-flags:v",
            "+bitexact",
            "-metadata:s:v",
            "encoder=",
        ]
        if keep_audio:
            cmd += ["-flags:a", "+bitexact", "-metadata:s:a", "encoder="]
        if dst_ext in (".mp4", ".mov", ".m4v"):
            cmd += ["-movflags", "+faststart"]
    else:
        cmd += ["-map", "0:a:0"]
        if audio_perturb:
            cmd += ["-af", "highpass=f=22,lowpass=f=18500,volume=0.995"]
        cmd += [
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-fflags",
            "+bitexact",
            "-flags:a",
            "+bitexact",
            "-metadata:s:a",
            "encoder=",
        ]
        cmd += _audio_codec_args(dst_ext)

    cmd.append(out_path)
    return cmd


def scrub_media(
    src: str,
    dst: str,
    *,
    mode: str = "remux",
    strip_audio: bool = False,
    video_crf: int = 21,
    audio_perturb: bool = True,
    ffmpeg_path: str = "",
) -> dict[str, Any]:
    """清理音视频文件中的元数据、来源指纹与潜在隐写特征。"""
    if not os.path.isfile(src):
        raise FileNotFoundError(f"找不到输入文件: {src}")

    norm_mode = (mode or "remux").strip().lower()
    if norm_mode not in ("remux", "reencode"):
        raise ValueError(f"不支持的处理模式: {mode}（可选 remux / reencode）")

    ff = find_ffmpeg(ffmpeg_path)
    if not ff:
        raise RuntimeError("未找到可用的 ffmpeg 可执行文件，请先配置 FFmpeg 路径")

    before = inspect_media(src, ffmpeg_path=ff)
    is_video = bool(before["is_video"])
    streams = before["streams"]
    has_audio = any(s.get("type") == "audio" for s in streams)
    width, height = _video_dimensions(streams)

    dst_abs = os.path.abspath(dst)
    src_abs = os.path.abspath(src)
    dst_dir = os.path.dirname(dst_abs) or "."
    os.makedirs(dst_dir, exist_ok=True)
    dst_ext = os.path.splitext(dst_abs)[1].lower() or os.path.splitext(src_abs)[1].lower()

    in_place = os.path.normcase(src_abs) == os.path.normcase(dst_abs)
    tmp_out = ""
    if in_place:
        fd, tmp_out = tempfile.mkstemp(prefix=".puretrace_", suffix=dst_ext, dir=dst_dir)
        os.close(fd)
        target_out = tmp_out
    else:
        target_out = dst_abs

    bytes_in = os.path.getsize(src_abs)

    try:
        if norm_mode == "remux":
            cmd = _build_remux_cmd(
                ff,
                src_abs,
                target_out,
                dst_ext=dst_ext,
                is_video=is_video,
                strip_audio=strip_audio,
                safe_map=False,
            )
            proc = _run_subprocess(cmd, timeout=600)
            if proc.returncode != 0:
                # iPhone MOV tmcd/data 轨道或 MP3 封面流与纯复制冲突时，自动回退仅映射音视频流
                retry_cmd = _build_remux_cmd(
                    ff,
                    src_abs,
                    target_out,
                    dst_ext=dst_ext,
                    is_video=is_video,
                    strip_audio=strip_audio,
                    safe_map=True,
                )
                proc = _run_subprocess(retry_cmd, timeout=600)
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                raise RuntimeError(f"FFmpeg 无损重封装失败: {err or f'exit {proc.returncode}'}")
        else:
            cmd = _build_reencode_cmd(
                ff,
                src_abs,
                target_out,
                dst_ext=dst_ext,
                is_video=is_video,
                has_audio=has_audio,
                strip_audio=strip_audio,
                video_crf=video_crf,
                audio_perturb=audio_perturb,
                width=width,
                height=height,
            )
            proc = _run_subprocess(cmd, timeout=1800)
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                raise RuntimeError(f"FFmpeg 重编码净化失败: {err or f'exit {proc.returncode}'}")

        if in_place:
            os.replace(target_out, dst_abs)
            tmp_out = ""
    except Exception:
        if tmp_out and os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass
        elif not in_place and os.path.exists(dst_abs):
            try:
                if os.path.getsize(dst_abs) == 0:
                    os.remove(dst_abs)
            except OSError:
                pass
        raise

    after = inspect_media(dst_abs, ffmpeg_path=ff)
    after_set = set(after["findings"])
    removed = [item for item in before["findings"] if item not in after_set]
    if strip_audio and is_video and has_audio:
        removed.append("已剥离音轨")

    return {
        "src": src,
        "dst": dst,
        "out_name": os.path.basename(dst),
        "bytes_in": bytes_in,
        "bytes_out": os.path.getsize(dst_abs),
        "mode": norm_mode,
        "is_video": is_video,
        "before": before,
        "after": after,
        "removed": removed,
        "ffmpeg": ff,
    }
