"""
媒体与文档痕迹清理（PureTrace v4.0.0）。

覆盖三层痕迹：
  L1 描述性元数据  EXIF(含GPS/相机/镜头) / XMP / IPTC / PNG tEXt·iTXt·zTXt / WebP·AVIF·TIFF·GIF 元数据
  L2 来源凭证      C2PA(JUMBF: APP11 / caBX / RIFF C2PA / JUMB)、XMP 的
                   DigitalSourceType=trainedAlgorithmicMedia / AI 生成参数（SD/ComfyUI/MJ/NAI）
  L3 隐写与可见水印 像素级微扰 + 微旋/裁边/重采样/色彩微抖/有损往返 + 纯 NumPy 区域修补（谐波扩散+纹理合成）

Office/PDF 侧清的是"作者、机器名、生成器版本、时间戳、批注作者、XMP 与内嵌图片元数据"这类可追溯指纹。

strip 模式优先做二进制段手术，不重编码像素；reencode 模式先按 EXIF 校正方向，
再做可选区域修补与抗水印像素变换，并严格按目标格式写出无元数据文件。
PDF 默认走 pypdf 结构级深度重建（丢弃增量历史、/Info、XMP、批注痕迹并剥离内嵌 JPEG 元数据），
加密或指定 compat 模式时平滑回退到等长字节覆盖模式。
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import re
import secrets
import struct
import zipfile
import zlib
from collections import deque
from html import unescape as html_unescape
from typing import TYPE_CHECKING
from xml.sax.saxutils import escape as xml_escape

if TYPE_CHECKING:
    import numpy as np
    from PIL import Image


IMG_EXTS = {
    ".jpg", ".jpeg", ".png", ".webp", ".avif", ".tif", ".tiff", ".bmp", ".gif",
}

AI_SOFTWARE = [
    "midjourney", "stable diffusion", "sdxl", "dall-e", "dall·e", "firefly",
    "flux", "imagen", "ideogram", "leonardo", "comfyui", "automatic1111",
    "novelai", "krea", "runway", "sora", "gpt-4o", "nano banana",
    "doubao", "jimeng", "keling", "kling", "gemini", "grok", "qwen",
    "kolors", "recraft", "adobe firefly", "c2pa",
]

AI_SOURCE_TAGS = [
    b"trainedAlgorithmicMedia", b"compositeWithTrainedAlgorithmicMedia",
    b"c2pa", b"jumb", b"urn:uuid",
]

_STANDALONE_JPEG_MARKERS = {0x01, 0xD8, 0xD9} | set(range(0xD0, 0xD8))

_EXT_KIND = {
    ".jpg": "jpeg",
    ".jpeg": "jpeg",
    ".png": "png",
    ".webp": "webp",
    ".avif": "avif",
    ".tif": "tiff",
    ".tiff": "tiff",
    ".bmp": "bmp",
    ".gif": "gif",
}

_FORMAT_SPEC = {
    "jpeg": ("JPEG", ".jpg", "image/jpeg"),
    "jpg": ("JPEG", ".jpg", "image/jpeg"),
    "png": ("PNG", ".png", "image/png"),
    "webp": ("WEBP", ".webp", "image/webp"),
    "avif": ("AVIF", ".avif", "image/avif"),
    "tiff": ("TIFF", ".tiff", "image/tiff"),
    "tif": ("TIFF", ".tiff", "image/tiff"),
    "bmp": ("BMP", ".bmp", "image/bmp"),
    "gif": ("GIF", ".gif", "image/gif"),
}

PNG_DROP = {
    b"tEXt", b"iTXt", b"zTXt", b"eXIf", b"tIME",
    b"caBX", b"oFFs", b"pCAL", b"sCAL",
}


def _find_all(buf: bytes, needles) -> list[str]:
    hits = []
    low = buf.lower()
    for n in needles:
        if isinstance(n, str):
            n = n.encode()
        if n.lower() in low:
            hits.append(n.decode("utf-8", "ignore"))
    return hits


def _trunc(val, limit: int = 260) -> str:
    if isinstance(val, bytes):
        text = val.decode("utf-8", "ignore")
    else:
        text = str(val)
    text = text.replace("\x00", "").strip()
    text = re.sub(r"\s+", " ", text)
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 3)].rstrip() + "..."


def _has_alpha(img) -> bool:
    return img.mode in ("RGBA", "LA", "PA", "RGBa", "La") or (
        img.mode == "P" and "transparency" in img.info
    )


def _flatten_rgb(img):
    """将含透明通道的图片安全合成到白色背景并转为 RGB。"""
    from PIL import Image

    if _has_alpha(img):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    if img.mode != "RGB":
        return img.convert("RGB")
    return img


def _image_kind(raw: bytes, ext: str = "") -> str:
    """按魔数认格式，认不出来才退回扩展名。"""
    if raw[:2] == b"\xff\xd8":
        return "jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    if len(raw) >= 12 and raw[4:8] == b"ftyp":
        head = raw[8:min(len(raw), 32)]
        if b"avif" in head or b"avis" in head or (
            b"mif1" in head and (ext or "").lower() == ".avif"
        ):
            return "avif"
    if raw[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if raw[:2] == b"BM":
        return "bmp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return _EXT_KIND.get((ext or "").lower(), "")


def _decode_png_text_chunk(ctype: bytes, payload: bytes) -> tuple[str, str] | None:
    """解码单条 PNG tEXt / zTXt / iTXt chunk，返回 (keyword, text)。"""
    nul = payload.find(b"\x00")
    if nul <= 0:
        return None
    kw = payload[:nul].decode("latin-1", "ignore").strip()
    rest = payload[nul + 1:]
    if ctype == b"tEXt":
        try:
            text = rest.decode("utf-8")
        except UnicodeDecodeError:
            text = rest.decode("latin-1", "ignore")
        return kw, text
    if ctype == b"zTXt":
        if len(rest) < 2:
            return kw, ""
        try:
            dec = zlib.decompress(rest[1:])
        except Exception:
            return kw, ""
        try:
            text = dec.decode("utf-8")
        except UnicodeDecodeError:
            text = dec.decode("latin-1", "ignore")
        return kw, text
    if ctype == b"iTXt":
        if len(rest) < 2:
            return kw, ""
        comp_flag = rest[0]
        p = rest[2:]
        n1 = p.find(b"\x00")
        if n1 < 0:
            return kw, ""
        p = p[n1 + 1:]
        n2 = p.find(b"\x00")
        if n2 < 0:
            return kw, ""
        data = p[n2 + 1:]
        if comp_flag == 1:
            try:
                data = zlib.decompress(data)
            except Exception:
                return kw, ""
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("latin-1", "ignore")
        return kw, text
    return None


def _avif_non_mdat_bytes(raw: bytes) -> bytes:
    """提取 AVIF/ISOBMFF 中除 mdat 以外的容器 box 字节，避免误扫像素码流。"""
    out = bytearray()
    i, n = 0, len(raw)
    while i + 8 <= n:
        sz, btype = struct.unpack(">I4s", raw[i:i + 8])
        hdr = 8
        if sz == 1:
            if i + 16 > n:
                break
            sz = struct.unpack(">Q", raw[i + 8:i + 16])[0]
            hdr = 16
        elif sz == 0:
            sz = n - i
        if sz < hdr or i + sz > n:
            break
        if btype != b"mdat":
            out += raw[i:i + sz]
        i += sz
    return bytes(out)


def _gif_meta_bytes(raw: bytes) -> bytes:
    """提取 GIF 的 Comment(0xFE) 与 Application(0xFF) 扩展块字节，跳过 LZW 像素流。"""
    out = bytearray()
    try:
        if len(raw) < 14:
            return b""
        packed = raw[10]
        i = 13
        if packed & 0x80:
            gct = 3 * (1 << ((packed & 0x07) + 1))
            i += gct
        n = len(raw)
        while i < n:
            intro = raw[i]
            i += 1
            if intro == 0x3B:  # Trailer
                break
            if intro == 0x2C:  # Image descriptor
                if i + 9 > n:
                    break
                l_packed = raw[i + 8]
                i += 9
                if l_packed & 0x80:
                    i += 3 * (1 << ((l_packed & 0x07) + 1))
                if i >= n:
                    break
                i += 1  # LZW minimum code size
                while i < n:
                    blen = raw[i]
                    i += 1
                    if blen == 0:
                        break
                    i += blen
            elif intro == 0x21:  # Extension
                if i >= n:
                    break
                label = raw[i]
                i += 1
                block = bytearray()
                while i < n:
                    blen = raw[i]
                    i += 1
                    if blen == 0:
                        break
                    block += raw[i:i + blen]
                    i += blen
                if label == 0xFE:
                    out += block
                elif label == 0xFF and not block.startswith((b"NETSCAPE2.0", b"ANIMEXTS1.0")):
                    out += block
            else:
                break
    except Exception:
        return bytes(out)
    return bytes(out)


def _pillow_meta_bytes(raw: bytes) -> bytes:
    """通过 Pillow 安全提取 EXIF/XMP/Comment 等元数据块（适用于 AVIF/TIFF/GIF）。"""
    out = bytearray()
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as im:
            for k in ("exif", "xmp", "XML:com.adobe.xmp", "comment", "photoshop"):
                v = im.info.get(k)
                if isinstance(v, bytes):
                    out += b"\n" + v
                elif isinstance(v, str) and v:
                    out += b"\n" + v.encode("utf-8", "ignore")
            try:
                ex = im.getexif()
                if ex:
                    for tag_id in (270, 271, 272, 305, 306, 315, 316, 33432, 700):
                        val = ex.get(tag_id)
                        if isinstance(val, bytes):
                            out += b"\n" + val
                        elif isinstance(val, str) and val:
                            out += b"\n" + val.encode("utf-8", "ignore")
                    ex_ifd = ex.get_ifd(0x8769)
                    if ex_ifd:
                        for tag_id in (36867, 36868, 37510, 42032, 42035, 42036):
                            val = ex_ifd.get(tag_id)
                            if isinstance(val, bytes):
                                out += b"\n" + val
                            elif isinstance(val, str) and val:
                                out += b"\n" + val.encode("utf-8", "ignore")
            except Exception:
                pass
            tag_v2 = getattr(im, "tag_v2", None)
            if tag_v2:
                for tid in (270, 271, 272, 305, 306, 315, 316, 700, 33432, 33723, 34377):
                    if tid in tag_v2:
                        val = tag_v2[tid]
                        if isinstance(val, bytes):
                            out += b"\n" + val
                        elif isinstance(val, str) and val:
                            out += b"\n" + val.encode("utf-8", "ignore")
    except Exception:
        pass
    return bytes(out)


def image_meta_blobs(raw: bytes) -> bytes:
    """只把「元数据段」拼起来，供 AI 指纹检索用。

    压缩后的像素流本身是伪随机字节：把整份文件丢进 `tag in raw` 里搜
    「sora / flux / jumb / gpt」这种 4 字节短词，稍微大一点的干净图几乎必中
    随机误报（`_find_all` 命中一次就报「残留」）。codeops 早就只搜元数据段了，
    这里补齐同样的做法；解析失败（坏图 / 未知格式）才退回整份字节。
    """
    out = bytearray()
    try:
        if raw[:2] == b"\xff\xd8":
            for marker, payload in _jpeg_segments(raw):
                if payload and (0xE0 <= marker <= 0xEF or marker == 0xFE):
                    out += payload
        elif raw[:8] == b"\x89PNG\r\n\x1a\n":
            i, n = 8, len(raw)
            while i + 12 <= n:
                length = struct.unpack(">I", raw[i:i + 4])[0]
                ctype = raw[i + 4:i + 8]
                end = i + 12 + length
                if end > n:
                    break
                if ctype in PNG_DROP or ctype in (b"iCCP", b"cICP"):
                    payload = raw[i + 8:end - 4]
                    out += payload
                    if ctype in (b"zTXt", b"iTXt"):
                        dec = _decode_png_text_chunk(ctype, payload)
                        if dec:
                            out += b"\n" + (dec[0] + ":" + dec[1]).encode("utf-8", "ignore")
                i = end
                if ctype == b"IEND":
                    break
        elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            i, n = 12, len(raw)
            while i + 8 <= n:
                fourcc = raw[i:i + 4]
                size = struct.unpack("<I", raw[i + 4:i + 8])[0]
                if i + 8 + size > n:
                    break
                if fourcc in (b"EXIF", b"XMP ", b"C2PA", b"JUMB", b"ICCP"):
                    out += raw[i + 8:i + 8 + size]
                i += 8 + size + (size & 1)
        elif len(raw) >= 12 and raw[4:8] == b"ftyp" and (
            b"avif" in raw[8:min(len(raw), 32)]
            or b"avis" in raw[8:min(len(raw), 32)]
            or b"mif1" in raw[8:min(len(raw), 32)]
        ):
            out += _avif_non_mdat_bytes(raw)
            out += _pillow_meta_bytes(raw)
        elif raw[:4] in (b"II*\x00", b"MM\x00*"):
            out += _pillow_meta_bytes(raw)
        elif raw[:6] in (b"GIF87a", b"GIF89a"):
            out += _gif_meta_bytes(raw)
            out += _pillow_meta_bytes(raw)
        elif raw[:2] == b"BM" and len(raw) >= 14:
            bf_size = struct.unpack("<I", raw[2:6])[0]
            if 14 <= bf_size < len(raw):
                out += raw[bf_size:]
        else:
            return raw
    except Exception:
        return raw
    return bytes(out)


def _jpeg_segments(data: bytes):
    """拆 JPEG 成 [(marker, payload_or_None)]，首尾 SOI/EOI 单列。"""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        raise ValueError("不是有效的 JPEG")
    segs = [(0xD8, None)]
    i = 2
    n = len(data)
    while i < n:
        if data[i] != 0xFF:
            i += 1
            continue
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = data[i]
        i += 1
        if marker == 0x00:
            continue
        if marker in _STANDALONE_JPEG_MARKERS:
            segs.append((marker, None))
            if marker == 0xD9:
                return segs
            continue
        if marker == 0xDA:
            segs.append((0xDA, b"\xff\xda" + data[i:]))
            return segs
        if i + 2 > n:
            raise ValueError("JPEG 段头截断")
        length = struct.unpack(">H", data[i:i + 2])[0]
        if length < 2 or i + length > n:
            raise ValueError(f"JPEG 段长度异常 ({length})")
        payload = data[i + 2:i + length]
        segs.append((marker, payload))
        i += length
    return segs


def _jpeg_rebuild(segs) -> bytes:
    out = bytearray(b"\xff\xd8")
    for marker, payload in segs:
        if marker == 0xD8:
            continue
        if marker == 0xDA:
            out += payload
            continue
        if payload is None:
            out += bytes([0xFF, marker])
            continue
        out += bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload
    return bytes(out)


def strip_jpeg(data: bytes) -> tuple[bytes, list[str]]:
    """删 APP1/APP11/APP13/COM 等元数据段，保留 JFIF(APP0)、ICC(APP2)、Adobe(APP14)。"""
    segs = _jpeg_segments(data)
    removed = []
    keep = []
    names = {
        0xE1: "APP1(EXIF/XMP)",
        0xEB: "APP11(JUMBF/C2PA)",
        0xEC: "APP12(Photoshop Ducky)",
        0xED: "APP13(IPTC/Photoshop)",
        0xFE: "COM",
        0xE3: "APP3",
        0xE5: "APP5",
        0xE7: "APP7",
        0xE9: "APP9",
        0xEF: "APP15",
    }
    for marker, payload in segs:
        if marker in names:
            removed.append(names[marker])
            continue
        if marker == 0xE2:
            if not (payload or b"").startswith(b"ICC_PROFILE"):
                removed.append("APP2(MPF/多图元数据)")
                continue
        keep.append((marker, payload))
    return _jpeg_rebuild(keep), removed


def strip_png(data: bytes) -> tuple[bytes, list[str]]:
    if len(data) < 8 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("不是有效的 PNG")
    out = bytearray(data[:8])
    removed = []
    i = 8
    n = len(data)
    while i + 12 <= n:
        length = struct.unpack(">I", data[i:i + 4])[0]
        ctype = data[i + 4:i + 8]
        end = i + 12 + length
        if end > n:
            raise ValueError("PNG chunk 截断")
        chunk = data[i:end]
        if ctype in PNG_DROP:
            removed.append(ctype.decode("latin-1"))
        else:
            out += chunk
        i = end
        if ctype == b"IEND":
            break
    return bytes(out), removed


def strip_webp(data: bytes) -> tuple[bytes, list[str]]:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ValueError("不是有效的 WebP")
    out = bytearray(b"RIFF\x00\x00\x00\x00WEBP")
    removed = []
    vp8x_offset = None
    i = 12
    n = len(data)
    while i + 8 <= n:
        fourcc = data[i:i + 4]
        size = struct.unpack("<I", data[i + 4:i + 8])[0]
        step = 8 + size + (size & 1)
        if i + 8 + size > n:
            raise ValueError("WebP chunk 截断")
        chunk = bytearray(data[i:min(i + step, n)])
        if len(chunk) < step:
            chunk.append(0)
        if fourcc in (b"EXIF", b"XMP ", b"C2PA", b"JUMB"):
            removed.append(fourcc.decode("latin-1").strip())
        else:
            if fourcc == b"VP8X" and size >= 10:
                vp8x_offset = len(out)
            out += chunk
        i += step
    if vp8x_offset is not None and removed:
        flags = out[vp8x_offset + 8]
        if "EXIF" in removed:
            flags &= ~0x08
        if "XMP" in removed:
            flags &= ~0x04
        out[vp8x_offset + 8] = flags
    struct.pack_into("<I", out, 4, len(out) - 8)
    return bytes(out), removed


# =============================================================================
# Deep Image Metadata X-Ray (v4.0.0)
# =============================================================================

_EXIF_ROOT_FIELDS = [
    (271, "Make", "medium"),
    (272, "Model", "medium"),
    (305, "Software", "medium"),
    (306, "DateTime", "medium"),
    (315, "Artist", "medium"),
    (33432, "Copyright", "medium"),
    (316, "HostComputer", "medium"),
    (274, "Orientation", "info"),
    (270, "ImageDescription", "info"),
]

_EXIF_SUB_FIELDS = [
    (36867, "DateTimeOriginal", "medium"),
    (36868, "DateTimeDigitized", "info"),
    (42036, "LensModel", "medium"),
    (42035, "LensMake", "info"),
    (42032, "CameraOwnerName", "high"),
    (42033, "BodySerialNumber", "high"),
    (42037, "LensSerialNumber", "high"),
    (37510, "UserComment", "info"),
]

_PILLOW_STRUCTURAL_INFO = {
    "dpi", "jfif", "jfif_version", "jfif_unit", "jfif_density",
    "gamma", "chromaticity", "srgb", "transparency", "icc_profile",
    "compression", "resolution", "loop", "background", "version",
    "duration", "exif", "xmp", "photoshop", "progressive", "interlace",
    "aspect", "bits", "extension", "adobe", "adobe_transform",
}

_AI_PNG_TEXT_MARKER = re.compile(
    r"(--(?:v|ar|style|stylize|chaos|niji|seed|weird)\b|job id\b|"
    r"\bsteps:\s*\d+|\bsampler:|\bcfg scale:|\bmodel hash:|"
    r'"(?:prompt|uc|steps|scale|sampler|seed)"\s*:|novelai|midjourney|stable diffusion|comfyui)',
    re.I,
)


def _rational_to_float(v) -> float | None:
    try:
        if isinstance(v, (tuple, list)) and len(v) == 2:
            num, den = float(v[0]), float(v[1])
            return num / den if den != 0 else None
        return float(v)
    except Exception:
        return None


def _dms_to_deg(dms) -> float | None:
    if not isinstance(dms, (tuple, list)) or len(dms) < 3:
        return None
    d = _rational_to_float(dms[0])
    m = _rational_to_float(dms[1])
    s = _rational_to_float(dms[2])
    if d is None or m is None or s is None:
        return None
    if math.isnan(d) or math.isnan(m) or math.isnan(s):
        return None
    return d + m / 60.0 + s / 3600.0


def _decode_user_comment(val) -> str:
    if isinstance(val, bytes):
        if val.startswith(b"ASCII\x00\x00\x00"):
            return val[8:].decode("utf-8", "ignore").strip("\x00 ")
        if val.startswith(b"UNICODE\x00"):
            body = val[8:]
            for enc in ("utf-16", "utf-16-be", "utf-16-le", "utf-8"):
                try:
                    return body.decode(enc).strip("\x00 ")
                except Exception:
                    continue
        if len(val) >= 8 and val[:8] == b"\x00" * 8:
            return val[8:].decode("utf-8", "ignore").strip("\x00 ")
        return val.decode("utf-8", "ignore").strip("\x00 ")
    return str(val).strip()


def _format_comfy_summary(key: str, text: str) -> str:
    """将 ComfyUI prompt/workflow JSON 压缩为简洁摘要（<= 260 字符）。"""
    try:
        obj = json.loads(text)
    except Exception:
        return _trunc(text, 260)

    if isinstance(obj, dict):
        if key.lower() == "workflow" and isinstance(obj.get("nodes"), list):
            nodes = obj["nodes"]
            types = []
            for nd in nodes:
                if isinstance(nd, dict) and nd.get("type"):
                    t = str(nd["type"])
                    if t not in types:
                        types.append(t)
            type_str = f": {', '.join(types[:4])}" if types else ""
            snippet = _trunc(json.dumps(obj, ensure_ascii=False), 140)
            return _trunc(f"ComfyUI workflow ({len(nodes)} nodes{type_str}) {snippet}", 260)

        node_count = len(obj)
        types = []
        prompt_snip = ""
        for val in obj.values():
            if not isinstance(val, dict):
                continue
            ct = val.get("class_type")
            if ct and str(ct) not in types:
                types.append(str(ct))
            inputs = val.get("inputs")
            if not prompt_snip and isinstance(inputs, dict):
                for tk in ("text", "prompt", "positive"):
                    tv = inputs.get(tk)
                    if isinstance(tv, str) and tv.strip():
                        prompt_snip = tv.strip()
                        break
        type_str = f": {', '.join(types[:4])}" if types else ""
        tail = f" — {prompt_snip}" if prompt_snip else f" — {text}"
        return _trunc(f"ComfyUI {key.lower()} ({node_count} nodes{type_str}){tail}", 260)

    return _trunc(text, 260)


def _extract_png_text_chunks(raw: bytes) -> tuple[list[tuple[str, str, str]], list[str]]:
    """返回 ([(chunk_type, keyword, text), ...], [segment_names])。"""
    texts: list[tuple[str, str, str]] = []
    segs: list[str] = []
    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        return texts, segs
    i, n = 8, len(raw)
    while i + 12 <= n:
        length = struct.unpack(">I", raw[i:i + 4])[0]
        ctype = raw[i + 4:i + 8]
        end = i + 12 + length
        if end > n:
            break
        if ctype in PNG_DROP:
            sname = ctype.decode("latin-1")
            segs.append(sname)
            if ctype in (b"tEXt", b"iTXt", b"zTXt"):
                dec = _decode_png_text_chunk(ctype, raw[i + 8:end - 4])
                if dec:
                    texts.append((sname, dec[0], dec[1]))
        i = end
        if ctype == b"IEND":
            break
    return texts, segs


def _scan_xmp_fields(blob_text: str) -> list[tuple[str, str]]:
    """从 XMP XML 文本中提取 CreatorTool / DigitalSourceType / HistorySoftwareAgent 等字段。"""
    found: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    targets = (
        ("CreatorTool", "CreatorTool"),
        ("DigitalSourceType", "DigitalSourceType"),
        ("HistorySoftwareAgent", "HistorySoftwareAgent"),
        ("softwareAgent", "HistorySoftwareAgent"),
    )
    for tag, label in targets:
        # Element form: <prefix:Tag ...>value</prefix:Tag>
        for m in re.finditer(
            rf"<(?:[A-Za-z0-9_-]+:)?{tag}(?:\s[^>]*)?>([^<]+)</(?:[A-Za-z0-9_-]+:)?{tag}>",
            blob_text,
            re.I,
        ):
            val = html_unescape(m.group(1)).strip()
            if val and (label, val) not in seen:
                seen.add((label, val))
                found.append((label, val))
        # Attribute form: prefix:Tag="value"
        for m in re.finditer(
            rf"(?:[A-Za-z0-9_-]+:)?{tag}\s*=\s*([\"'])([^\"']+)\1",
            blob_text,
            re.I,
        ):
            val = html_unescape(m.group(2)).strip()
            if val and (label, val) not in seen:
                seen.add((label, val))
                found.append((label, val))
    return found


def inspect_image_detail(raw: bytes, filename: str = "") -> dict:
    """深度图像元数据 X-Ray：解析 EXIF(含GPS/相机/镜头)、PNG AI 参数、C2PA/XMP 与风险评级。"""
    from PIL import Image

    ext = os.path.splitext(filename or "")[1].lower()
    kind = _image_kind(raw, ext)
    fmt = (kind or ext.lstrip(".") or "UNKNOWN").upper()
    width = 0
    height = 0
    mode = ""
    has_alpha = False

    privacy_items: list[dict] = []
    ai_items: list[dict] = []
    segments: list[str] = []

    priv_seen: set[tuple[str, str]] = set()
    ai_seen: set[tuple[str, str]] = set()

    def _add_priv(key: str, val, severity: str = "info") -> None:
        v = _trunc(val, 260)
        if not v:
            return
        sig = (key, v)
        if sig not in priv_seen:
            priv_seen.add(sig)
            privacy_items.append({"key": key, "value": v, "severity": severity})

    def _add_ai(key: str, val, severity: str = "high") -> None:
        v = _trunc(val, 260)
        if not v:
            return
        sig = (key, v)
        if sig not in ai_seen:
            ai_seen.add(sig)
            ai_items.append({"key": key, "value": v, "severity": severity})

    # 1. Container-level segment enumeration
    if raw[:2] == b"\xff\xd8":
        try:
            jnames = {
                0xE1: "APP1(EXIF/XMP)",
                0xEB: "APP11(JUMBF/C2PA)",
                0xEC: "APP12(Ducky)",
                0xED: "APP13(IPTC/Photoshop)",
                0xFE: "COM",
                0xE3: "APP3",
                0xE5: "APP5",
                0xE7: "APP7",
                0xE9: "APP9",
                0xEF: "APP15",
            }
            for marker, payload in _jpeg_segments(raw):
                if marker == 0xE1:
                    if (payload or b"").startswith(b"Exif"):
                        segments.append("APP1(EXIF)")
                    elif b"http://ns.adobe.com/xap" in (payload or b"")[:64] or b"xmpmeta" in (payload or b""):
                        segments.append("APP1(XMP)")
                    else:
                        segments.append("APP1(EXIF/XMP)")
                elif marker in jnames:
                    segments.append(jnames[marker])
                elif marker == 0xE2 and not (payload or b"").startswith(b"ICC_PROFILE"):
                    segments.append("APP2(MPF)")
        except Exception:
            pass
    elif raw[:8] == b"\x89PNG\r\n\x1a\n":
        png_texts, png_segs = _extract_png_text_chunks(raw)
        segments.extend(png_segs)
    elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        segments.extend(_image_meta_kinds(raw))
    else:
        png_texts = []

    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        png_texts = []

    # 2. Pillow image header, EXIF (root + 0x8769 + 0x8825), info chunks
    extra_xmp_blobs: list[str] = []
    im_info_texts: dict[str, str] = {}
    try:
        with Image.open(io.BytesIO(raw)) as im:
            fmt = (im.format or fmt or "UNKNOWN").upper()
            width, height = im.size
            mode = im.mode
            has_alpha = _has_alpha(im)

            # Collect format-specific metadata segment indicators for AVIF/TIFF/GIF
            if fmt in ("AVIF", "TIFF", "GIF"):
                if im.info.get("exif"):
                    segments.append("EXIF")
                if im.info.get("xmp") or im.info.get("XML:com.adobe.xmp"):
                    segments.append("XMP")
                if im.info.get("comment"):
                    segments.append("Comment")
                if im.info.get("photoshop"):
                    segments.append("Photoshop")

            for xk in ("xmp", "XML:com.adobe.xmp"):
                xv = im.info.get(xk)
                if isinstance(xv, bytes):
                    extra_xmp_blobs.append(xv.decode("utf-8", "ignore"))
                elif isinstance(xv, str) and xv:
                    extra_xmp_blobs.append(xv)

            # Decode EXIF root + ExifOffset(0x8769) + GPSInfo(0x8825)
            exif = im.getexif()
            if exif:
                for tag_id, label, sev in _EXIF_ROOT_FIELDS:
                    val = exif.get(tag_id)
                    if val is None or val == "":
                        continue
                    sval = _trunc(val, 260)
                    if not sval:
                        continue
                    _add_priv(label, sval, sev)
                    if fmt == "TIFF" and "EXIF" not in segments and tag_id != 274:
                        segments.append("EXIF")
                    if label in ("Software", "ImageDescription", "Artist"):
                        sw_hits = _find_all(sval.encode("utf-8", "ignore"), AI_SOFTWARE)
                        if sw_hits:
                            _add_ai(f"EXIF:{label}", sval, "high")

                # TIFF-stored XMP tag 700
                xmp_tag = exif.get(700)
                if isinstance(xmp_tag, bytes) and xmp_tag:
                    extra_xmp_blobs.append(xmp_tag.decode("utf-8", "ignore"))
                    if "XMP" not in segments:
                        segments.append("XMP")

                # ExifOffset sub-IFD (0x8769)
                try:
                    exif_ifd = exif.get_ifd(0x8769)
                except Exception:
                    exif_ifd = {}
                if exif_ifd:
                    for tag_id, label, sev in _EXIF_SUB_FIELDS:
                        val = exif_ifd.get(tag_id)
                        if val is None or val == "":
                            continue
                        if tag_id == 37510:
                            sval = _trunc(_decode_user_comment(val), 260)
                        else:
                            sval = _trunc(val, 260)
                        if not sval:
                            continue
                        _add_priv(label, sval, sev)
                        if label == "UserComment":
                            if _find_all(sval.encode("utf-8", "ignore"), AI_SOFTWARE) or _AI_PNG_TEXT_MARKER.search(sval):
                                _add_ai("EXIF:UserComment", sval, "high")

                # GPSInfo sub-IFD (0x8825)
                try:
                    gps_ifd = exif.get_ifd(0x8825)
                except Exception:
                    gps_ifd = {}
                if gps_ifd:
                    lat = _dms_to_deg(gps_ifd.get(2))
                    lon = _dms_to_deg(gps_ifd.get(4))
                    lat_ref = gps_ifd.get(1, "N")
                    lon_ref = gps_ifd.get(3, "E")
                    if isinstance(lat_ref, bytes):
                        lat_ref = lat_ref.decode("ascii", "ignore")
                    if isinstance(lon_ref, bytes):
                        lon_ref = lon_ref.decode("ascii", "ignore")
                    lat_ref = (str(lat_ref).strip().upper()[:1] or "N")
                    lon_ref = (str(lon_ref).strip().upper()[:1] or "E")
                    if lat is not None and lon is not None:
                        if lat < 0:
                            lat = abs(lat)
                            lat_ref = "S"
                        if lon < 0:
                            lon = abs(lon)
                            lon_ref = "W"
                        coord_str = f"{lat:.4f}°{lat_ref}, {lon:.4f}°{lon_ref}"
                        alt = _rational_to_float(gps_ifd.get(6))
                        if alt is not None and not math.isnan(alt):
                            alt_ref = gps_ifd.get(5, 0)
                            if alt_ref in (1, b"\x01"):
                                alt = -abs(alt)
                            coord_str += f" (海拔 {alt:.1f}m)"
                        _add_priv("GPS", coord_str, "high")
                    else:
                        _add_priv("GPS", f"含 GPSInfo 字段 ({len(gps_ifd)} 项)", "high")

            # Gather remaining Pillow text info (PNG/GIF/etc.)
            for k, v in im.info.items():
                kl = str(k).lower()
                if kl in _PILLOW_STRUCTURAL_INFO:
                    continue
                if isinstance(v, (str, bytes)):
                    sval = v.decode("utf-8", "ignore") if isinstance(v, bytes) else v
                    if sval.strip():
                        im_info_texts[str(k)] = sval
    except Exception:
        pass

    # 3. PNG text chunks + im.info text analysis (SD/A1111, ComfyUI, Midjourney/NovelAI)
    combined_texts: list[tuple[str, str]] = []
    seen_kw: set[tuple[str, str]] = set()
    for _ctype, kw, txt in png_texts:
        if txt.strip():
            key_sig = (kw.lower(), txt[:80])
            if key_sig not in seen_kw:
                seen_kw.add(key_sig)
                combined_texts.append((kw, txt))
    for kw, txt in im_info_texts.items():
        if txt.strip():
            key_sig = (kw.lower(), txt[:80])
            if key_sig not in seen_kw:
                seen_kw.add(key_sig)
                combined_texts.append((kw, txt))

    # Detect whether this image carries NovelAI / Midjourney / SD generation context
    png_ai_context = False
    for kw, txt in combined_texts:
        kl = kw.lower()
        if kl in ("parameters", "prompt", "workflow", "dream", "sd-metadata", "generation_data"):
            png_ai_context = True
            break
        if _find_all(txt.encode("utf-8", "ignore"), AI_SOFTWARE) or _AI_PNG_TEXT_MARKER.search(txt):
            png_ai_context = True
            break

    for kw, txt in combined_texts:
        kl = kw.lower()
        if kl == "xml:com.adobe.xmp":
            extra_xmp_blobs.append(txt)
            continue
        if kl == "parameters":
            _add_ai("PNG:parameters (Stable Diffusion/A1111)", txt, "high")
        elif kl in ("prompt", "workflow"):
            _add_ai(f"PNG:{kw} (ComfyUI)", _format_comfy_summary(kw, txt), "high")
        elif kl in ("dream", "sd-metadata", "generation_data"):
            _add_ai(f"PNG:{kw}", txt, "high")
        elif kl in ("description", "comment", "software", "title", "source"):
            is_ai_val = bool(
                _find_all(txt.encode("utf-8", "ignore"), AI_SOFTWARE)
                or _AI_PNG_TEXT_MARKER.search(txt)
                or png_ai_context
            )
            if is_ai_val:
                _add_ai(f"PNG:{kw}", txt, "high")
            else:
                sev = "medium" if kl in ("software", "source") else "info"
                _add_priv(f"Text:{kw}", txt, sev)
        else:
            if _find_all(txt.encode("utf-8", "ignore"), AI_SOFTWARE):
                _add_ai(f"Text:{kw}", txt, "high")
            else:
                sev = "medium" if kl in ("author", "copyright", "creator", "creation time") else "info"
                _add_priv(f"Text:{kw}", txt, sev)

    # 4. Scan metadata blobs for AI_SOFTWARE, IPTC/XMP AI source, C2PA/JUMBF, XMP tags
    meta_blob = image_meta_blobs(raw)
    if extra_xmp_blobs:
        meta_blob = meta_blob + b"\n" + "\n".join(extra_xmp_blobs).encode("utf-8", "ignore")

    sw_hits = _find_all(meta_blob, AI_SOFTWARE)
    if sw_hits:
        _add_ai("AI 软件指纹", ", ".join(dict.fromkeys(sw_hits)), "high")

    src_hits = _find_all(
        meta_blob,
        ["trainedAlgorithmicMedia", "compositeWithTrainedAlgorithmicMedia"],
    )
    if src_hits:
        _add_ai("AI 来源凭证 (IPTC/XMP)", ", ".join(dict.fromkeys(src_hits)), "high")

    low_blob = meta_blob.lower()
    has_c2pa = (
        b"jumb" in low_blob
        or b"cabx" in low_blob
        or b"c2pa" in low_blob
        or any("C2PA" in s or "JUMBF" in s or s == "caBX" or s == "JUMB" for s in segments)
    )
    if has_c2pa:
        _add_ai("C2PA / JUMBF 内容凭证", "检测到 C2PA/JUMBF 清单或签名容器", "high")
        if fmt == "AVIF" and "JUMBF/C2PA" not in segments:
            segments.append("JUMBF/C2PA")

    blob_text = meta_blob.decode("utf-8", "ignore")
    for xkey, xval in _scan_xmp_fields(blob_text):
        if xkey == "DigitalSourceType":
            if "algorithmic" in xval.lower() or "trained" in xval.lower():
                _add_ai(f"XMP:{xkey}", xval, "high")
            else:
                _add_priv(f"XMP:{xkey}", xval, "info")
        else:
            if _find_all(xval.encode("utf-8", "ignore"), AI_SOFTWARE):
                _add_ai(f"XMP:{xkey}", xval, "high")
            else:
                _add_priv(f"XMP:{xkey}", xval, "medium")

    segments = list(dict.fromkeys(segments))

    # 5. Compute risk level & concise summary
    has_high = any(it["severity"] == "high" for it in ai_items) or any(
        it["severity"] == "high" for it in privacy_items
    )
    has_med = any(it["severity"] == "medium" for it in ai_items) or any(
        it["severity"] == "medium" for it in privacy_items
    )
    if has_high:
        risk_level = "high"
    elif has_med:
        risk_level = "medium"
    elif privacy_items or segments:
        risk_level = "low"
    else:
        risk_level = "clean"

    if risk_level == "clean":
        summary = "干净：未检出 EXIF/XMP/GPS 或 AI 生成指纹"
    else:
        parts = []
        if ai_items:
            parts.append(f"{len(ai_items)} 项 AI/来源指纹")
        if privacy_items:
            has_gps = any(it["key"] == "GPS" for it in privacy_items)
            parts.append(
                f"{len(privacy_items)} 项隐私元数据" + ("（含 GPS 定位）" if has_gps else "")
            )
        if not parts and segments:
            parts.append(f"{len(segments)} 个元数据段")
        lvl_label = {"high": "高风险", "medium": "中风险", "low": "低风险"}[risk_level]
        summary = f"{lvl_label}：检出 " + "、".join(parts)

    return {
        "format": fmt,
        "width": width,
        "height": height,
        "mode": mode,
        "size_bytes": len(raw),
        "has_alpha": has_alpha,
        "risk_level": risk_level,
        "privacy_items": privacy_items,
        "ai_items": ai_items,
        "segments": segments,
        "summary": summary,
    }


# =============================================================================
# Pure-NumPy Visible Watermark Inpainting & Privacy Redaction (v4.0.0)
# =============================================================================

def _split_mask_rois(mask: np.ndarray, pad: int) -> list[tuple[int, int, int, int]]:
    """把二值掩码拆分为若干不重叠的外扩 ROI (y0, y1, x0, x1)，加速大图局部修补。"""
    import numpy as np

    h, w = mask.shape
    ys, xs = np.nonzero(mask)
    if ys.size == 0:
        return []
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1

    # Single ROI is already compact enough
    if (y1 - y0) * (x1 - x0) <= 520 * 520:
        return [(max(0, y0 - pad), min(h, y1 + pad), max(0, x0 - pad), min(w, x1 + pad))]

    # Coarse grid connected components (16px blocks) for multi-corner watermarks
    step = 16
    gh = (h + step - 1) // step
    gw = (w + step - 1) // step
    pad_h = gh * step - h
    pad_w = gw * step - w
    m_pad = np.pad(mask, ((0, pad_h), (0, pad_w)), mode="constant", constant_values=False)
    grid = m_pad.reshape(gh, step, gw, step).any(axis=(1, 3))

    visited = np.zeros((gh, gw), dtype=bool)
    boxes: list[list[int]] = []
    gy_idx, gx_idx = np.nonzero(grid)
    for sy, sx in zip(gy_idx.tolist(), gx_idx.tolist()):
        if visited[sy, sx]:
            continue
        q = deque([(sy, sx)])
        visited[sy, sx] = True
        min_y = max_y = sy
        min_x = max_x = sx
        while q:
            cy, cx = q.popleft()
            if cy < min_y:
                min_y = cy
            if cy > max_y:
                max_y = cy
            if cx < min_x:
                min_x = cx
            if cx > max_x:
                max_x = cx
            for dy in (-1, 0, 1):
                ny = cy + dy
                if ny < 0 or ny >= gh:
                    continue
                for dx in (-1, 0, 1):
                    nx = cx + dx
                    if nx < 0 or nx >= gw or visited[ny, nx] or not grid[ny, nx]:
                        continue
                    visited[ny, nx] = True
                    q.append((ny, nx))
        by0 = max(0, min_y * step - pad)
        by1 = min(h, (max_y + 1) * step + pad)
        bx0 = max(0, min_x * step - pad)
        bx1 = min(w, (max_x + 1) * step + pad)
        boxes.append([by0, by1, bx0, bx1])

    # Merge any overlapping padded boxes
    merged = True
    while merged and len(boxes) > 1:
        merged = False
        out: list[list[int]] = []
        used = [False] * len(boxes)
        for i in range(len(boxes)):
            if used[i]:
                continue
            a = boxes[i][:]
            used[i] = True
            for j in range(i + 1, len(boxes)):
                if used[j]:
                    continue
                b = boxes[j]
                if not (a[1] <= b[0] or b[1] <= a[0] or a[3] <= b[2] or b[3] <= a[2]):
                    a[0] = min(a[0], b[0])
                    a[1] = max(a[1], b[1])
                    a[2] = min(a[2], b[2])
                    a[3] = max(a[3], b[3])
                    used[j] = True
                    merged = True
            out.append(a)
        boxes = out

    return [(b[0], b[1], b[2], b[3]) for b in boxes]


def _bilinear_upsample_f32(src: np.ndarray, out_h: int, out_w: int) -> np.ndarray:
    """纯 NumPy float32 双线性上采样，保留连续渐变无 uint8 量化阶梯。"""
    import numpy as np

    in_h, in_w = src.shape[:2]
    if in_h == out_h and in_w == out_w:
        return src.copy()
    if in_h == 1 and in_w == 1:
        return np.broadcast_to(src, (out_h, out_w, src.shape[2])).copy()

    y = (np.arange(out_h, dtype=np.float32) + 0.5) * (in_h / float(out_h)) - 0.5
    x = (np.arange(out_w, dtype=np.float32) + 0.5) * (in_w / float(out_w)) - 0.5
    y = np.clip(y, 0.0, max(0.0, in_h - 1.0))
    x = np.clip(x, 0.0, max(0.0, in_w - 1.0))

    y0 = np.floor(y).astype(np.int32)
    x0 = np.floor(x).astype(np.int32)
    y1 = np.minimum(y0 + 1, in_h - 1)
    x1 = np.minimum(x0 + 1, in_w - 1)

    wy = (y - y0)[:, None, None]
    wx = (x - x0)[None, :, None]

    top = src[y0][:, x0] * (1.0 - wx) + src[y0][:, x1] * wx
    bot = src[y1][:, x0] * (1.0 - wx) + src[y1][:, x1] * wx
    return (top * (1.0 - wy) + bot * wy).astype(np.float32)


def _harmonic_diffuse_roi(
    orig: np.ndarray,
    mask: np.ndarray,
    iters_per_scale: int = 32,
) -> np.ndarray:
    """多尺度粗到细 Red-Black SOR 谐波扩散修补（纯 NumPy float32）。"""
    import numpy as np

    h, w, _ = orig.shape
    if not mask.any():
        return orig.copy()
    if mask.all():
        mean_col = orig.mean(axis=(0, 1), keepdims=True)
        return np.broadcast_to(mean_col, orig.shape).astype(np.float32).copy()

    # Build masked-weighted 2x pyramid so watermark pixels NEVER contaminate coarse scales
    levels: list[tuple[np.ndarray, np.ndarray]] = [(orig.astype(np.float32), mask)]
    cur_img = levels[0][0]
    cur_mask = mask
    while min(cur_img.shape[0], cur_img.shape[1]) > 8 and cur_mask.any():
        ch, cw = cur_img.shape[:2]
        ph = ch & 1
        pw = cw & 1
        img_p = np.pad(cur_img, ((0, ph), (0, pw), (0, 0)), mode="edge")
        val_p = np.pad((~cur_mask).astype(np.float32), ((0, ph), (0, pw)), mode="edge")
        nh = (ch + ph) // 2
        nw = (cw + pw) // 2
        v_sum = val_p.reshape(nh, 2, nw, 2).sum(axis=(1, 3))
        iv_sum = (img_p * val_p[..., None]).reshape(nh, 2, nw, 2, 3).sum(axis=(1, 3))
        next_mask = v_sum < 0.5
        next_img = np.zeros((nh, nw, 3), dtype=np.float32)
        valid = ~next_mask
        if valid.any():
            next_img[valid] = iv_sum[valid] / v_sum[valid, None]
        levels.append((next_img, next_mask))
        cur_img = next_img
        cur_mask = next_mask

    # Initialize deepest level masked pixels from nearest ring mean
    u, m = levels[-1]
    u = u.copy()
    if m.any():
        if (~m).any():
            # Dilate valid mean outward so even large holes start from nearest boundary color
            known = ~m
            fill = u.copy()
            for _ in range(max(u.shape[0], u.shape[1])):
                if known.all():
                    break
                fp = np.pad(fill, ((1, 1), (1, 1), (0, 0)), mode="edge")
                kp = np.pad(known.astype(np.float32), ((1, 1), (1, 1)), mode="constant", constant_values=0.0)
                ksum = kp[:-2, 1:-1] + kp[2:, 1:-1] + kp[1:-1, :-2] + kp[1:-1, 2:]
                fsum = (
                    fp[:-2, 1:-1] * kp[:-2, 1:-1, None]
                    + fp[2:, 1:-1] * kp[2:, 1:-1, None]
                    + fp[1:-1, :-2] * kp[1:-1, :-2, None]
                    + fp[1:-1, 2:] * kp[1:-1, 2:, None]
                )
                upd = (~known) & (ksum > 0.5)
                if not upd.any():
                    break
                fill[upd] = fsum[upd] / ksum[upd, None]
                known = known | upd
            if not known.all():
                fill[~known] = fill[known].mean(axis=0)
            u[m] = fill[m]
        else:
            u[:] = orig[~mask].mean(axis=0)

    # Coarse -> fine upsampling + Red-Black SOR harmonic relaxation
    omega = 1.65
    one_minus_w = 1.0 - omega
    for lvl in range(len(levels) - 1, -1, -1):
        lvl_img, lvl_mask = levels[lvl]
        lh, lw = lvl_img.shape[:2]
        if lvl < len(levels) - 1:
            up = _bilinear_upsample_f32(u, lh, lw)
            u = lvl_img.copy()
            u[lvl_mask] = up[lvl_mask]
        if not lvl_mask.any():
            continue

        buf = np.empty((lh + 2, lw + 2, 3), dtype=np.float32)
        buf[1:-1, 1:-1] = u
        yy, xx = np.indices((lh, lw))
        parity = ((yy + xx) & 1) == 0
        red_m = lvl_mask & parity
        blk_m = lvl_mask & (~parity)
        has_red = bool(red_m.any())
        has_blk = bool(blk_m.any())
        n_iters = iters_per_scale if lvl == 0 else max(24, iters_per_scale - 4)

        for _ in range(n_iters):
            buf[0, 1:-1] = buf[1, 1:-1]
            buf[-1, 1:-1] = buf[-2, 1:-1]
            buf[:, 0] = buf[:, 1]
            buf[:, -1] = buf[:, -2]
            if has_red:
                avg = 0.25 * (
                    buf[:-2, 1:-1] + buf[2:, 1:-1] + buf[1:-1, :-2] + buf[1:-1, 2:]
                )
                buf[1:-1, 1:-1][red_m] = (
                    one_minus_w * buf[1:-1, 1:-1][red_m] + omega * avg[red_m]
                )
            buf[0, 1:-1] = buf[1, 1:-1]
            buf[-1, 1:-1] = buf[-2, 1:-1]
            buf[:, 0] = buf[:, 1]
            buf[:, -1] = buf[:, -2]
            if has_blk:
                avg = 0.25 * (
                    buf[:-2, 1:-1] + buf[2:, 1:-1] + buf[1:-1, :-2] + buf[1:-1, 2:]
                )
                buf[1:-1, 1:-1][blk_m] = (
                    one_minus_w * buf[1:-1, 1:-1][blk_m] + omega * avg[blk_m]
                )

        # Two isotropic 8-neighbor smoothing passes inside mask to eliminate diagonal stepping
        for _ in range(2):
            buf[0, 1:-1] = buf[1, 1:-1]
            buf[-1, 1:-1] = buf[-2, 1:-1]
            buf[:, 0] = buf[:, 1]
            buf[:, -1] = buf[:, -2]
            avg8 = (
                0.15 * (buf[:-2, 1:-1] + buf[2:, 1:-1] + buf[1:-1, :-2] + buf[1:-1, 2:])
                + 0.10 * (buf[:-2, :-2] + buf[:-2, 2:] + buf[2:, :-2] + buf[2:, 2:])
            )
            buf[1:-1, 1:-1][lvl_mask] = avg8[lvl_mask]

        u = buf[1:-1, 1:-1].copy()

    return np.clip(u, 0.0, 255.0)


def _inward_feather_weight(mask: np.ndarray, radius: float = 1.5, min_in: float = 0.65) -> np.ndarray:
    """生成掩码外严格为 0.0、掩码内边界平滑过渡到 1.0 的融合权重。"""
    import numpy as np
    from PIL import Image, ImageFilter

    m_u8 = (mask.astype(np.uint8) * 255)
    soft = np.asarray(
        Image.fromarray(m_u8, "L").filter(ImageFilter.GaussianBlur(radius=radius)),
        dtype=np.float32,
    ) / 255.0
    return np.where(mask, np.clip(soft * 1.45, min_in, 1.0), 0.0).astype(np.float32)


def _patch_texture_roi(
    orig: np.ndarray,
    mask: np.ndarray,
    strength: int = 14,
) -> np.ndarray:
    """智能纹理修补：多尺度谐波扩散低频底图 + 周围干净领口高频残差 Hann 窗无缝合成。"""
    import numpy as np
    from PIL import Image, ImageFilter

    base = _harmonic_diffuse_roi(orig, mask, iters_per_scale=32)
    h, w, _ = orig.shape
    if (~mask).sum() < 16:
        return base

    # Compute watermark-free low-frequency surface by blurring diffused-filled image
    filled = np.where(mask[..., None], base, orig)
    low_img = Image.fromarray(np.clip(filled, 0, 255).astype(np.uint8), "RGB").filter(
        ImageFilter.GaussianBlur(radius=3)
    )
    low_freq = np.asarray(low_img, dtype=np.float32)
    residual = orig - low_freq  # Clean high-frequency texture on all (~mask) collar pixels

    # Precompute 2D integral image of mask to locate valid clean (unmasked) patches in O(1)
    m_int = np.zeros((h + 1, w + 1), dtype=np.int32)
    m_int[1:, 1:] = np.cumsum(np.cumsum(mask.astype(np.int32), axis=0), axis=1)

    lf_int = np.zeros((h + 1, w + 1, 3), dtype=np.float64)
    lf_int[1:, 1:] = np.cumsum(np.cumsum(low_freq.astype(np.float64), axis=0), axis=1)

    # Choose largest patch size that yields clean unmasked collar patches
    ys, xs = np.nonzero(mask)
    mh = int(ys.max() - ys.min()) + 1
    mw = int(xs.max() - xs.min()) + 1
    pref_p = max(12, min(28, int(strength) + 10, max(12, min(mh, mw))))
    cand_sizes = [p for p in (pref_p, 20, 16, 12, 8) if p <= min(h, w)]

    p = 0
    cy_all = cx_all = None
    for try_p in dict.fromkeys(cand_sizes):
        if try_p < 6 or h < try_p or w < try_p:
            continue
        msum = (
            m_int[try_p:, try_p:]
            - m_int[:-try_p, try_p:]
            - m_int[try_p:, :-try_p]
            + m_int[:-try_p, :-try_p]
        )
        valid_y, valid_x = np.nonzero(msum == 0)
        if valid_y.size > 0:
            p = try_p
            cy_all, cx_all = valid_y, valid_x
            break

    if p == 0 or cy_all is None or cx_all is None:
        return base

    # Subsample up to 480 clean collar candidates evenly for fast vectorized matching
    n_cand = cy_all.size
    if n_cand > 480:
        idx = np.linspace(0, n_cand - 1, 480, dtype=np.int32)
        cy = cy_all[idx]
        cx = cx_all[idx]
    else:
        cy = cy_all
        cx = cx_all

    area = float(p * p)
    cand_mean = (
        lf_int[cy + p, cx + p]
        - lf_int[cy, cx + p]
        - lf_int[cy + p, cx]
        + lf_int[cy, cx]
    ) / area
    cand_mean = cand_mean.astype(np.float32)  # (N, 3)
    cand_pos = np.stack([cy.astype(np.float32), cx.astype(np.float32)], axis=1)  # (N, 2)

    # Raised-cosine (Hann) 2D overlap-add window -> seamless tile blending
    t1d = np.hanning(p + 2)[1:-1].astype(np.float32)
    win = np.outer(t1d, t1d)  # (p, p)
    stride = max(4, p // 2)

    tex_sum = np.zeros((h, w, 3), dtype=np.float32)
    w_sum = np.zeros((h, w), dtype=np.float32)

    y_min = max(0, int(ys.min()) - stride)
    y_max = min(h - p, int(ys.max()))
    x_min = max(0, int(xs.min()) - stride)
    x_max = min(w - p, int(xs.max()))

    y_starts = list(range(y_min, y_max + 1, stride))
    if not y_starts or y_starts[-1] < y_max:
        y_starts.append(max(0, y_max))
    x_starts = list(range(x_min, x_max + 1, stride))
    if not x_starts or x_starts[-1] < x_max:
        x_starts.append(max(0, x_max))

    top_k = min(3, len(cy))
    tile_idx = 0
    for ty in y_starts:
        for tx in x_starts:
            # Skip tiles that don't overlap the mask
            if not mask[ty:ty + p, tx:tx + p].any():
                continue
            target_col = base[ty:ty + p, tx:tx + p].mean(axis=(0, 1))
            cdiff = np.sum((cand_mean - target_col) ** 2, axis=1)
            sdiff = (cand_pos[:, 0] - ty) ** 2 + (cand_pos[:, 1] - tx) ** 2
            score = cdiff + 0.08 * sdiff
            if top_k > 1:
                best_k = np.argpartition(score, top_k - 1)[:top_k]
                best_k = best_k[np.argsort(score[best_k])]
                pick = int(best_k[tile_idx % top_k])
            else:
                pick = int(np.argmin(score))
            tile_idx += 1
            sy = int(cy[pick])
            sx = int(cx[pick])
            patch_res = residual[sy:sy + p, sx:sx + p]
            # Slight deterministic flip variation across tiles to avoid periodic stamp look
            if tile_idx & 1:
                patch_res = patch_res[:, ::-1]
            if (tile_idx >> 1) & 1:
                patch_res = patch_res[::-1, :]
            tex_sum[ty:ty + p, tx:tx + p] += win[..., None] * patch_res
            w_sum[ty:ty + p, tx:tx + p] += win

    has_tex = w_sum > 1e-6
    synth = np.zeros_like(base)
    synth[has_tex] = tex_sum[has_tex] / w_sum[has_tex, None]
    return np.clip(base + synth, 0.0, 255.0)


def inpaint_image(
    img: Image.Image,
    mask_img: Image.Image,
    method: str = "patch",
    strength: int = 14,
) -> Image.Image:
    """纯 NumPy 可见水印修补与隐私遮挡（patch/diffuse/mosaic/blur），完整保留透明通道。"""
    import numpy as np
    from PIL import Image, ImageFilter

    orig_mode = img.mode
    alpha = None
    if _has_alpha(img):
        rgba = img.convert("RGBA")
        r, g, b, alpha = rgba.split()
        rgb = Image.merge("RGB", (r, g, b))
    else:
        rgb = img.convert("RGB")

    mask_l = mask_img.convert("L")
    if mask_l.size != rgb.size:
        mask_l = mask_l.resize(rgb.size, Image.BILINEAR)
    m = np.asarray(mask_l) > 127
    if not m.any():
        return img.copy()

    meth = (method or "patch").strip().lower()
    if meth not in ("patch", "diffuse", "mosaic", "blur"):
        meth = "patch"

    arr = np.asarray(rgb, dtype=np.float32)
    out = arr.copy()
    h, w, _ = arr.shape

    if meth == "mosaic":
        blk = max(4, int(strength))
        ys, xs = np.nonzero(m)
        y0 = (int(ys.min()) // blk) * blk
        x0 = (int(xs.min()) // blk) * blk
        y1 = min(h, ((int(ys.max()) // blk) + 1) * blk)
        x1 = min(w, ((int(xs.max()) // blk) + 1) * blk)
        roi = arr[y0:y1, x0:x1]
        rh, rw = roi.shape[:2]
        ph = (blk - (rh % blk)) % blk
        pw = (blk - (rw % blk)) % blk
        roi_p = np.pad(roi, ((0, ph), (0, pw), (0, 0)), mode="edge")
        ny = (rh + ph) // blk
        nx = (rw + pw) // blk
        blocks = roi_p.reshape(ny, blk, nx, blk, 3).mean(axis=(1, 3))
        mosaic_roi = np.repeat(np.repeat(blocks, blk, axis=0), blk, axis=1)[:rh, :rw]
        m_roi = m[y0:y1, x0:x1]
        out[y0:y1, x0:x1][m_roi] = mosaic_roi[m_roi]

    elif meth == "blur":
        rad = max(3, int(strength))
        pad = rad * 3 + 6
        for y0, y1, x0, x1 in _split_mask_rois(m, pad=pad):
            roi_img = rgb.crop((x0, y0, x1, y1))
            blur_roi = np.asarray(
                roi_img.filter(ImageFilter.GaussianBlur(radius=rad)),
                dtype=np.float32,
            )
            m_roi = m[y0:y1, x0:x1]
            weight = _inward_feather_weight(m_roi, radius=2.0, min_in=0.60)[..., None]
            orig_roi = arr[y0:y1, x0:x1]
            out[y0:y1, x0:x1] = orig_roi * (1.0 - weight) + blur_roi * weight

    elif meth == "diffuse":
        pad = max(24, min(64, int(strength) * 2 + 12))
        for y0, y1, x0, x1 in _split_mask_rois(m, pad=pad):
            orig_roi = arr[y0:y1, x0:x1]
            m_roi = m[y0:y1, x0:x1]
            diffused = _harmonic_diffuse_roi(orig_roi, m_roi, iters_per_scale=32)
            weight = _inward_feather_weight(m_roi, radius=1.5, min_in=0.72)[..., None]
            out[y0:y1, x0:x1] = orig_roi * (1.0 - weight) + diffused * weight

    else:  # "patch"
        pad = max(28, min(72, int(strength) * 2 + 18))
        for y0, y1, x0, x1 in _split_mask_rois(m, pad=pad):
            orig_roi = arr[y0:y1, x0:x1]
            m_roi = m[y0:y1, x0:x1]
            patched = _patch_texture_roi(orig_roi, m_roi, strength=strength)
            weight = _inward_feather_weight(m_roi, radius=1.5, min_in=0.72)[..., None]
            out[y0:y1, x0:x1] = orig_roi * (1.0 - weight) + patched * weight

    # Guarantee unmasked pixels stay 100% bit-exact untouched
    out_u8 = np.clip(np.rint(out), 0, 255).astype(np.uint8)
    orig_u8 = np.asarray(rgb, dtype=np.uint8)
    out_u8[~m] = orig_u8[~m]

    res = Image.fromarray(out_u8, "RGB")
    if alpha is not None:
        r, g, b = res.split()
        return Image.merge("RGBA", (r, g, b, alpha))
    if orig_mode == "L":
        return res.convert("L")
    return res


# =============================================================================
# Quality Metrics & x20 Amplified Difference Heatmap (v4.0.0)
# =============================================================================

def _box_mean_f64(arr: np.ndarray, k: int) -> np.ndarray:
    """纯 NumPy float64 积分图快速均值滤波（供窗口 SSIM 计算使用）。"""
    import numpy as np

    h, w, c = arr.shape
    k = max(1, min(k, h, w))
    if k == 1:
        return arr.astype(np.float64, copy=False)
    r_pre = k // 2
    r_post = k - 1 - r_pre
    padded = np.pad(
        arr.astype(np.float64, copy=False),
        ((r_pre, r_post), (r_pre, r_post), (0, 0)),
        mode="edge",
    )
    cs = np.zeros((padded.shape[0] + 1, padded.shape[1] + 1, c), dtype=np.float64)
    cs[1:, 1:] = np.cumsum(np.cumsum(padded, axis=0), axis=1)
    s = cs[k:, k:] - cs[:-k, k:] - cs[k:, :-k] + cs[:-k, :-k]
    return s / float(k * k)


def compute_image_metrics(orig_img: Image.Image, clean_img: Image.Image) -> dict:
    """计算 PSNR / 窗口 SSIM / 变更像素占比，并生成 ×20 放大差异热力图 PNG base64。"""
    import numpy as np
    from PIL import Image

    a_img = _flatten_rgb(orig_img)
    b_img = _flatten_rgb(clean_img)
    if b_img.size != a_img.size:
        b_img = b_img.resize(a_img.size, Image.LANCZOS)

    a_u8 = np.asarray(a_img, dtype=np.uint8)
    b_u8 = np.asarray(b_img, dtype=np.uint8)
    a = a_u8.astype(np.float64)
    b = b_u8.astype(np.float64)

    diff = a - b
    mse = float(np.mean(diff * diff))
    if mse <= 1e-12:
        psnr = 99.9
    else:
        psnr = min(99.9, float(10.0 * np.log10((255.0 * 255.0) / mse)))

    # Windowed SSIM using float64 box filter (C1=(0.01*255)^2, C2=(0.03*255)^2)
    win = min(7, a.shape[0], a.shape[1])
    mu_a = _box_mean_f64(a, win)
    mu_b = _box_mean_f64(b, win)
    mu_a2 = mu_a * mu_a
    mu_b2 = mu_b * mu_b
    mu_ab = mu_a * mu_b
    sig_a2 = np.maximum(0.0, _box_mean_f64(a * a, win) - mu_a2)
    sig_b2 = np.maximum(0.0, _box_mean_f64(b * b, win) - mu_b2)
    sig_ab = _box_mean_f64(a * b, win) - mu_ab

    c1 = 6.5025
    c2 = 58.5225
    num = (2.0 * mu_ab + c1) * (2.0 * sig_ab + c2)
    den = (mu_a2 + mu_b2 + c1) * (sig_a2 + sig_b2 + c2)
    ssim = float(np.clip(np.mean(num / den), 0.0, 1.0))

    max_ch_diff = np.max(np.abs(a_u8.astype(np.int16) - b_u8.astype(np.int16)), axis=2)
    changed_pct = float(np.mean(max_ch_diff >= 1) * 100.0)

    # x20 amplified difference heatmap (#0a0f18 -> #2dd4bf -> #f43f5e -> #fbbf24)
    t = np.clip((max_ch_diff.astype(np.float32) * 20.0) / 255.0, 0.0, 1.0)
    stops = np.array([0.0, 0.35, 0.70, 1.0], dtype=np.float32)
    r_lut = np.array([10.0, 45.0, 244.0, 251.0], dtype=np.float32)
    g_lut = np.array([15.0, 212.0, 63.0, 191.0], dtype=np.float32)
    b_lut = np.array([24.0, 191.0, 94.0, 36.0], dtype=np.float32)

    flat_t = t.ravel()
    hm = np.empty((a.shape[0], a.shape[1], 3), dtype=np.uint8)
    hm[..., 0] = np.interp(flat_t, stops, r_lut).reshape(t.shape).astype(np.uint8)
    hm[..., 1] = np.interp(flat_t, stops, g_lut).reshape(t.shape).astype(np.uint8)
    hm[..., 2] = np.interp(flat_t, stops, b_lut).reshape(t.shape).astype(np.uint8)

    hm_img = Image.fromarray(hm, "RGB")
    if hm_img.width > 960:
        nh = max(1, int(round(hm_img.height * (960.0 / hm_img.width))))
        hm_img = hm_img.resize((960, nh), Image.BILINEAR)

    buf = io.BytesIO()
    hm_img.save(buf, "PNG", optimize=True)
    diff_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    return {
        "psnr": round(psnr, 2),
        "ssim": round(ssim, 4),
        "changed_pct": round(changed_pct, 2),
        "mse": round(mse, 4),
        "diff_b64": diff_b64,
    }


# =============================================================================
# Pixel Perturbation & Image Scrubbing (Backwards-compatible + Pro v4.0.0)
# =============================================================================

def perturb(img, sigma: float = 1.0, rounds: int = 1, seed: int | None = 7):
    """加极小高斯噪声。sigma<=1.2 时肉眼不可辨，且保留透明通道。"""
    import numpy as np
    from PIL import Image

    if sigma <= 0:
        return img

    alpha = None
    if _has_alpha(img):
        rgba = img.convert("RGBA")
        r, g, b, alpha = rgba.split()
        base = Image.merge("RGB", (r, g, b))
        mode = "RGB"
    elif img.mode == "L":
        base = img
        mode = "L"
    else:
        base = img.convert("RGB")
        mode = "RGB"

    arr = np.asarray(base).astype(np.float32)
    rng = np.random.default_rng(seed)
    for _ in range(max(1, rounds)):
        noise = rng.normal(0.0, sigma, arr.shape).astype(np.float32)
        arr = np.clip(arr + noise, 0, 255)
    out_img = Image.fromarray(arr.astype(np.uint8), mode)
    if alpha is not None:
        r, g, b = out_img.split()
        return Image.merge("RGBA", (r, g, b, alpha))
    return out_img


def _encode_image(img, fmt: str, quality: int = 92, has_alpha: bool = False) -> bytes:
    """按目标格式写出干净无元数据字节，JPEG/BMP 自动白底去透明，PNG/WebP/AVIF/TIFF 保留透明。"""
    q = max(1, min(100, int(quality)))
    fmt_u = fmt.upper()
    buf = io.BytesIO()
    if fmt_u == "JPEG":
        out_im = _flatten_rgb(img)
        out_im.save(
            buf,
            "JPEG",
            quality=q,
            subsampling=2,
            optimize=True,
            progressive=False,
        )
        return buf.getvalue()
    if fmt_u == "WEBP":
        out_im = img.convert("RGBA" if has_alpha else "RGB")
        out_im.save(buf, "WEBP", quality=q, method=6)
        return buf.getvalue()
    if fmt_u == "AVIF":
        out_im = img.convert("RGBA" if has_alpha else "RGB")
        out_im.save(buf, "AVIF", quality=q)
        return buf.getvalue()
    if fmt_u == "TIFF":
        out_im = img.convert("RGBA" if has_alpha else "RGB")
        out_im.save(buf, "TIFF", compression="tiff_deflate")
        return buf.getvalue()
    if fmt_u == "BMP":
        out_im = _flatten_rgb(img)
        out_im.save(buf, "BMP")
        return buf.getvalue()
    if fmt_u == "GIF":
        out_im = img.convert("RGBA" if has_alpha else "RGB")
        out_im.save(buf, "GIF")
        return buf.getvalue()

    # Default: PNG
    out_im = img.convert("RGBA" if has_alpha else "RGB")
    out_im.save(buf, "PNG", optimize=True)
    raw_png = buf.getvalue()
    clean_png, _ = strip_png(raw_png)
    return clean_png


def scrub_image(
    src: str,
    dst: str,
    mode: str = "reencode",
    noise: float = 1.0,
    quality: int = 92,
    crops: int = 0,
) -> dict:
    from PIL import Image, ImageOps

    with open(src, "rb") as f:
        raw = f.read()
    src_ext = os.path.splitext(src)[1].lower()
    dst_ext = os.path.splitext(dst)[1].lower() or src_ext

    before_hits = _find_all(
        image_meta_blobs(raw),
        AI_SOFTWARE + [t.decode() for t in AI_SOURCE_TAGS],
    )
    kind = _image_kind(raw, src_ext)

    removed = []
    work = raw
    strip_ok = False
    try:
        if kind == "jpeg":
            work, removed = strip_jpeg(raw)
            work, r2 = strip_jpeg(work)
            removed += r2
            strip_ok = True
        elif kind == "png":
            work, removed = strip_png(raw)
            strip_ok = True
        elif kind == "webp":
            work, removed = strip_webp(raw)
            strip_ok = True
        else:
            if kind in ("avif", "tiff", "bmp", "gif"):
                removed.append(f"{kind.upper()} 格式自动重编码清理元数据")
            else:
                removed.append(f"认不出图片格式（{src_ext or '无后缀'}），直接重编码")
    except Exception as e:
        removed.append(f"段解析失败({e})，改走重编码")
        strip_ok = False

    same_family = _EXT_KIND.get(dst_ext) == kind
    if mode == "strip" and not same_family:
        removed.append(
            "标记为无损剥离，但输出后缀和真实格式不一致（或认不出格式），已改走重编码，确保写出的是合法图片"
        )

    if mode == "strip" and strip_ok and same_family:
        out = work
        try:
            with Image.open(io.BytesIO(raw)) as probe:
                orientation = int(probe.getexif().get(274, 1) or 1)
            if orientation not in (0, 1):
                removed.append(
                    f"方向标记 Orientation={orientation} 随元数据一起删掉了：个别看图器里照片会躺倒，要保持方向请改用「重编码」模式"
                )
        except Exception:
            pass
    else:
        with Image.open(io.BytesIO(raw)) as im_raw:
            img = ImageOps.exif_transpose(im_raw)
            img.load()

        has_alpha = _has_alpha(img)

        if mode == "reencode":
            if noise > 0:
                img = perturb(img, sigma=noise)
            if crops:
                w, h = img.size
                d = max(1, int(min(w, h) * 0.002))
                if w > 2 * d and h > 2 * d:
                    img = img.crop((d, d, w - d, h - d)).resize((w, h), Image.LANCZOS)

        dst_kind = _EXT_KIND.get(dst_ext, "png")
        pil_fmt = _FORMAT_SPEC.get(dst_kind, ("PNG", ".png", "image/png"))[0]
        out = _encode_image(img, pil_fmt, quality=quality, has_alpha=has_alpha)

    with open(dst, "wb") as f:
        f.write(out)

    after_hits = _find_all(
        image_meta_blobs(out),
        AI_SOFTWARE + [t.decode() for t in AI_SOURCE_TAGS],
    )
    return {
        "src": src,
        "dst": dst,
        "bytes_in": len(raw),
        "bytes_out": len(out),
        "removed_segments": sorted(set(removed)) or ["（无）"],
        "before_hits": before_hits or ["（无）"],
        "after_hits": after_hits or ["（无）"],
        "mode": mode,
        "noise_sigma": noise if mode == "reencode" else 0,
        "quality": quality,
    }


def _rotate_inscribed(img, angle_deg: float):
    """微角度旋转并自动裁剪最大内接矩形后缩放回原尺寸，绝不留黑角。"""
    from PIL import Image

    w, h = img.size
    rad = math.radians(abs(angle_deg))
    if rad <= 1e-6 or w < 8 or h < 8:
        return img
    cos_a = math.cos(rad)
    sin_a = math.sin(rad)
    scale = min(w / (w * cos_a + h * sin_a), h / (w * sin_a + h * cos_a))
    nw = max(4, int(math.floor(w * scale)) - 2)
    nh = max(4, int(math.floor(h * scale)) - 2)
    if nw >= w or nh >= h:
        return img
    work = img.convert("RGBA") if _has_alpha(img) else img.convert("RGB")
    rot = work.rotate(angle_deg, resample=Image.BICUBIC, expand=False)
    left = (w - nw) // 2
    top = (h - nh) // 2
    cropped = rot.crop((left, top, left + nw, top + nh))
    return cropped.resize((w, h), Image.LANCZOS)


def _apply_color_jitter(img, jitter: float, rng):
    """随机微调亮度/对比度/饱和度/Gamma（float32），保留透明通道。"""
    import numpy as np
    from PIL import Image

    j = min(0.25, max(0.0, float(jitter)))
    if j <= 0.0:
        return img

    alpha = None
    if _has_alpha(img):
        rgba = img.convert("RGBA")
        r, g, b, alpha = rgba.split()
        base = Image.merge("RGB", (r, g, b))
    else:
        base = img.convert("RGB")

    arr = np.asarray(base, dtype=np.float32) / 255.0
    b_delta = float(rng.uniform(-j, j))
    c_fac = 1.0 + float(rng.uniform(-j, j))
    s_fac = 1.0 + float(rng.uniform(-j, j))
    gamma = 1.0 + float(rng.uniform(-j, j))

    arr = np.power(np.clip(arr, 0.0, 1.0), gamma)
    arr = (arr - 0.5) * c_fac + 0.5 + b_delta
    lum = (
        0.299 * arr[..., 0] + 0.587 * arr[..., 1] + 0.114 * arr[..., 2]
    )[..., None]
    arr = lum + (arr - lum) * s_fac
    out_u8 = np.clip(arr * 255.0, 0.0, 255.0).astype(np.uint8)
    out = Image.fromarray(out_u8, "RGB")
    if alpha is not None:
        r, g, b = out.split()
        return Image.merge("RGBA", (r, g, b, alpha))
    return out


def _jpeg_roundtrip_img(img, quality: int = 91):
    """将 RGB 经内存 JPEG(Q=91) 往返一次以破坏隐写频域载体，透明通道独立保留。"""
    from PIL import Image

    alpha = None
    if _has_alpha(img):
        rgba = img.convert("RGBA")
        r, g, b, alpha = rgba.split()
        rgb = Image.merge("RGB", (r, g, b))
    else:
        rgb = img.convert("RGB")

    buf = io.BytesIO()
    rgb.save(buf, "JPEG", quality=quality, subsampling=2, optimize=True)
    buf.seek(0)
    with Image.open(buf) as j_im:
        out = j_im.convert("RGB")
        out.load()
    if alpha is not None:
        r, g, b = out.split()
        return Image.merge("RGBA", (r, g, b, alpha))
    return out


def _decode_mask_b64(mask_b64: str):
    from PIL import Image

    s = (mask_b64 or "").strip()
    if s.startswith("data:") and "," in s:
        s = s.split(",", 1)[1]
    raw = base64.b64decode(s)
    with Image.open(io.BytesIO(raw)) as im:
        out = im.convert("L")
        out.load()
    return out


def scrub_image_pro(
    src: str,
    dst: str,
    *,
    preset: str = "balanced",
    mode: str = "reencode",
    noise: float = 1.0,
    quality: int = 92,
    crop_pct: float = 0.0,
    rotate_deg: float = 0.0,
    color_jitter: float = 0.0,
    rescale_pct: float = 0.0,
    jpeg_roundtrip: bool = False,
    out_format: str = "keep",
    max_dim: int = 0,
    target_kb: int = 0,
    mask_ops: list[dict] | None = None,
    seed: int | None = None,
) -> dict:
    """PureTrace v4.0.0 专业图像一站式清理管线：预设 + 区域修补 + 抗水印变换 + 目标体积 + 质量评估。"""
    import numpy as np
    from PIL import Image, ImageOps

    used_seed = secrets.randbits(32) if seed is None else int(seed)
    rng = np.random.default_rng(used_seed)

    preset_key = (preset or "balanced").strip().lower()
    eff_mode = (mode or "reencode").strip().lower()
    eff_noise = float(noise)
    eff_quality = max(1, min(100, int(quality)))
    eff_crop = float(crop_pct)
    eff_rotate = float(rotate_deg)
    eff_jitter = float(color_jitter)
    eff_rescale = float(rescale_pct)
    eff_jrt = bool(jpeg_roundtrip)

    if preset_key == "strip":
        eff_mode = "strip"
        eff_noise = 0.0
        eff_jitter = 0.0
        eff_crop = 0.0
        eff_rotate = 0.0
        eff_rescale = 0.0
        eff_jrt = False
    elif preset_key == "gentle":
        eff_mode = "reencode"
        eff_noise = 0.5
        eff_jitter = 0.004
        eff_crop = 0.0
        eff_rotate = 0.0
        eff_rescale = 0.0
        eff_jrt = False
        eff_quality = max(eff_quality, 92)
    elif preset_key == "balanced":
        eff_mode = "reencode"
        eff_noise = 1.1
        eff_jitter = 0.010
        eff_crop = 0.6
        eff_rotate = 0.15
        eff_rescale = 0.0
        eff_jrt = False
    elif preset_key == "strong":
        eff_mode = "reencode"
        eff_noise = 1.9
        eff_jitter = 0.018
        eff_crop = 1.4
        eff_rotate = 0.35
        eff_rescale = 96.0
        eff_jrt = True
    # "custom" keeps caller-provided values as-is

    with open(src, "rb") as f:
        raw = f.read()

    src_ext = os.path.splitext(src)[1].lower()
    dst_base, dst_ext_orig = os.path.splitext(dst)
    dst_ext_orig = dst_ext_orig.lower()
    kind = _image_kind(raw, src_ext)

    before_detail = inspect_image_detail(raw, os.path.basename(src))
    before_hits = _find_all(
        image_meta_blobs(raw),
        AI_SOFTWARE + [t.decode() for t in AI_SOURCE_TAGS],
    )

    with Image.open(io.BytesIO(raw)) as im_raw:
        orig_img = ImageOps.exif_transpose(im_raw)
        orig_img.load()

    img = orig_img.copy()
    has_alpha = _has_alpha(img)

    # Resolve target format, mime, and output file path
    out_fmt_key = (out_format or "keep").strip().lower().lstrip(".")
    if out_fmt_key == "keep" or not out_fmt_key:
        target_kind = kind or _EXT_KIND.get(dst_ext_orig) or "png"
        pil_fmt, default_ext, out_mime = _FORMAT_SPEC.get(
            target_kind, ("PNG", ".png", "image/png")
        )
        final_dst = dst if dst_ext_orig else (dst_base + default_ext)
        if dst_ext_orig and _EXT_KIND.get(dst_ext_orig) != target_kind:
            final_dst = dst_base + default_ext
    else:
        pil_fmt, target_ext, out_mime = _FORMAT_SPEC.get(
            out_fmt_key, ("PNG", ".png", "image/png")
        )
        final_dst = dst_base + target_ext

    actions: list[str] = []
    removed_segments: list[str] = []
    used_quality = eff_quality
    ops = [op for op in (mask_ops or []) if isinstance(op, dict) and op.get("mask_b64")]

    # Fast strict binary lossless strip path when eligible
    can_binary_strip = (
        eff_mode == "strip"
        and not ops
        and int(max_dim) <= 0
        and int(target_kb) <= 0
        and (out_fmt_key == "keep" or not out_fmt_key)
        and kind in ("jpeg", "png", "webp")
        and _EXT_KIND.get(os.path.splitext(final_dst)[1].lower()) == kind
    )

    out_bytes: bytes | None = None
    if can_binary_strip:
        try:
            if kind == "jpeg":
                work, rem1 = strip_jpeg(raw)
                work, rem2 = strip_jpeg(work)
                removed_segments.extend(rem1 + rem2)
                out_bytes = work
            elif kind == "png":
                out_bytes, rem1 = strip_png(raw)
                removed_segments.extend(rem1)
            elif kind == "webp":
                out_bytes, rem1 = strip_webp(raw)
                removed_segments.extend(rem1)
            actions.append("二进制无损剥离元数据段")
        except Exception as e:
            actions.append(f"二进制剥离回退无元数据重存({e})")
            out_bytes = None

    if out_bytes is None:
        # Collect original segment names for report
        removed_segments.extend(before_detail.get("segments") or [])

        # Apply mask operations first (visible watermark inpainting / redaction)
        for op in ops:
            try:
                m_img = _decode_mask_b64(op["mask_b64"])
                op_method = str(op.get("method") or "patch").strip().lower()
                op_strength = int(op.get("strength", 14))
                img = inpaint_image(img, m_img, method=op_method, strength=op_strength)
                actions.append(f"区域修补({op_method}, 强度={op_strength})")
            except Exception as e:
                actions.append(f"区域修补跳过({e})")

        # Apply anti-watermark pixel transforms in reencode mode
        if eff_mode == "reencode":
            if eff_rotate > 0:
                deg = min(15.0, abs(eff_rotate)) * (1.0 if rng.random() >= 0.5 else -1.0)
                img = _rotate_inscribed(img, deg)
                actions.append(f"微旋无黑角裁剪({deg:+.2f}°)")

            if eff_crop > 0:
                w, h = img.size
                frac = min(0.20, eff_crop / 100.0)
                dx = max(1, int(round(w * frac)))
                dy = max(1, int(round(h * frac)))
                if w > 2 * dx + 2 and h > 2 * dy + 2:
                    img = img.crop((dx, dy, w - dx, h - dy)).resize((w, h), Image.LANCZOS)
                    actions.append(f"边缘微裁({eff_crop:.2f}%)")

            if 0.0 < eff_rescale < 100.0:
                w, h = img.size
                sc = max(0.25, min(0.995, eff_rescale / 100.0))
                nw = max(2, int(round(w * sc)))
                nh = max(2, int(round(h * sc)))
                if (nw, nh) != (w, h):
                    img = img.resize((nw, nh), Image.LANCZOS).resize((w, h), Image.LANCZOS)
                    actions.append(f"频域破坏重采样({eff_rescale:.1f}%)")

            if eff_jitter > 0:
                img = _apply_color_jitter(img, eff_jitter, rng)
                actions.append(f"色彩微抖(±{eff_jitter:.3f})")

            if eff_noise > 0:
                img = perturb(img, sigma=eff_noise, seed=used_seed)
                actions.append(f"像素微扰(σ={eff_noise:.2f})")

            if eff_jrt and pil_fmt != "JPEG":
                img = _jpeg_roundtrip_img(img, quality=91)
                actions.append("JPEG有损往返(Q=91)")
        else:
            actions.append(f"无元数据重存({pil_fmt})")

        # Optional proportional max_dim downscale
        if int(max_dim) > 0:
            w, h = img.size
            if max(w, h) > int(max_dim):
                ratio = int(max_dim) / float(max(w, h))
                nw = max(1, int(round(w * ratio)))
                nh = max(1, int(round(h * ratio)))
                img = img.resize((nw, nh), Image.LANCZOS)
                actions.append(f"限边缩放({w}×{h}→{nw}×{nh})")

        has_alpha = _has_alpha(img)

        # Encode with optional target_kb auto-compression
        if int(target_kb) > 0:
            limit_bytes = int(target_kb) * 1024
            if pil_fmt in ("JPEG", "WEBP", "AVIF"):
                cand = _encode_image(img, pil_fmt, quality=used_quality, has_alpha=has_alpha)
                if len(cand) <= limit_bytes:
                    out_bytes = cand
                    actions.append(f"目标体积达标(≤{target_kb}KB, Q={used_quality})")
                else:
                    lo, hi = 25, min(96, used_quality)
                    if hi < lo:
                        hi = lo
                    best_bytes = None
                    best_q = 25
                    while lo <= hi:
                        mid = (lo + hi) // 2
                        trial = _encode_image(img, pil_fmt, quality=mid, has_alpha=has_alpha)
                        if len(trial) <= limit_bytes:
                            best_bytes = trial
                            best_q = mid
                            lo = mid + 1
                        else:
                            hi = mid - 1
                    if best_bytes is not None:
                        out_bytes = best_bytes
                        used_quality = best_q
                        actions.append(f"目标体积二分压缩(≤{target_kb}KB, Q={used_quality})")
                    else:
                        out_bytes = _encode_image(img, pil_fmt, quality=25, has_alpha=has_alpha)
                        used_quality = 25
                        actions.append(
                            f"目标体积压缩已达最低质量(Q=25, 实际 {len(out_bytes) / 1024:.1f}KB)"
                        )
            elif pil_fmt == "PNG":
                cand = _encode_image(img, "PNG", quality=used_quality, has_alpha=has_alpha)
                if len(cand) <= limit_bytes:
                    out_bytes = cand
                    actions.append(f"PNG 体积已满足 ≤{target_kb}KB")
                else:
                    best_png = cand
                    q_method = Image.Quantize.FASTOCTREE if has_alpha else Image.Quantize.MEDIANCUT
                    src_q = img.convert("RGBA" if has_alpha else "RGB")
                    for n_col in (256, 128, 64):
                        q_img = src_q.quantize(colors=n_col, method=q_method)
                        q_buf = io.BytesIO()
                        q_img.save(q_buf, "PNG", optimize=True)
                        q_bytes, _ = strip_png(q_buf.getvalue())
                        if len(q_bytes) < len(best_png):
                            best_png = q_bytes
                        if len(best_png) <= limit_bytes:
                            actions.append(f"PNG 调色板量化压缩({n_col}色, ≤{target_kb}KB)")
                            break
                    else:
                        actions.append(
                            f"PNG 无损格式量化后仍为 {len(best_png) / 1024:.1f}KB（超过 {target_kb}KB，建议改选 JPEG/WebP/AVIF）"
                        )
                    out_bytes = best_png
            else:
                out_bytes = _encode_image(img, pil_fmt, quality=used_quality, has_alpha=has_alpha)
                if len(out_bytes) > limit_bytes:
                    actions.append(
                        f"{pil_fmt} 不支持有损质量调节（实际 {len(out_bytes) / 1024:.1f}KB > {target_kb}KB）"
                    )
        else:
            out_bytes = _encode_image(img, pil_fmt, quality=used_quality, has_alpha=has_alpha)

    with open(final_dst, "wb") as f:
        f.write(out_bytes)

    with Image.open(io.BytesIO(out_bytes)) as f_im:
        final_img = ImageOps.exif_transpose(f_im)
        final_img.load()

    after_detail = inspect_image_detail(out_bytes, os.path.basename(final_dst))
    after_hits = _find_all(
        image_meta_blobs(out_bytes),
        AI_SOFTWARE + [t.decode() for t in AI_SOURCE_TAGS],
    )
    metrics = compute_image_metrics(orig_img, final_img)

    return {
        "src": src,
        "dst": final_dst,
        "out_name": os.path.basename(final_dst),
        "mime": out_mime,
        "dims_in": [orig_img.width, orig_img.height],
        "dims_out": [final_img.width, final_img.height],
        "bytes_in": len(raw),
        "bytes_out": len(out_bytes),
        "before_detail": before_detail,
        "after_detail": after_detail,
        "removed_segments": sorted(set(removed_segments)) or ["（无）"],
        "before_hits": before_hits or ["（无）"],
        "after_hits": after_hits or ["（无）"],
        "metrics": metrics,
        "actions": actions or ["元数据清理"],
        "mode": eff_mode,
        "preset": preset_key,
        "quality": used_quality,
        "seed": used_seed,
    }


# =============================================================================
# Office Scrubbing (OOXML)
# =============================================================================

OFFICE_DROP = [
    ("docProps/core.xml", [
        "dc:creator", "cp:lastModifiedBy", "cp:lastPrinted",
        "dcterms:created", "dcterms:modified", "dc:description",
    ]),
    ("docProps/app.xml", [
        "Application", "AppVersion", "Company", "Manager", "Template",
    ]),
]

_OFFICE_APP_NAME = {
    ".docx": "Microsoft Office Word",
    ".xlsx": "Microsoft Excel",
    ".pptx": "Microsoft PowerPoint",
}

_OFFICE_TRACE_PROP = re.compile(
    r"(author|creator|lastmodified|company|manager|generator|producer|"
    r"application|appversion|template|gpt|openai|copilot|deepseek|claude|"
    r"doubao|qwen|kimi|midjourney|stable ?diffusion|comfyui|ai[ _-]?trace)",
    re.I,
)
_OFFICE_AUTHOR_ATTR = re.compile(
    r'(\b[A-Za-z0-9]+:(?:author|lastModifiedBy|initials)\s*=\s*")([^"]*)(")'
)
_OFFICE_RSID_ATTR = re.compile(r'\s+w:rsid[A-Za-z0-9]*\s*=\s*"[^"]*"')
_OFFICE_DATE_ATTR = re.compile(r'(\bw:date\s*=\s*")([^"]*)(")')
_OFFICE_NAME_ATTR = re.compile(
    r'(\b(?:[A-Za-z0-9]+:)?(?:name|initials|displayName|userId|email)\s*=\s*")([^"]*)(")'
)
_OFFICE_AUTHOR_ELEM = re.compile(
    r"(<((?:[A-Za-z0-9]+:)?author)(?:\s[^>]*)?>)([^<]*)(</\2>)"
)
_COMMENT_AUTHOR_EXACT = ("ppt/commentAuthors.xml",)
_COMMENT_AUTHOR_PREFIX = (
    "xl/persons/",
    "xl/comments",
    "xl/threadedComments/",
    "ppt/comments/",
)


def _is_comment_author_member(member: str) -> bool:
    """批注作者可能落在哪些 OOXML 成员里。

    旧版写成 `member in ("ppt/commentAuthors.xml", "xl/persons/")`：
    "xl/persons/person.xml" 永远不等于前缀 "xl/persons/"，于是新版 Excel 的
    批注作者（displayName / userId）在清理和探测里都被整段跳过。
    """
    return member in _COMMENT_AUTHOR_EXACT or member.startswith(_COMMENT_AUTHOR_PREFIX)


_CUSTOM_PROP = re.compile(
    r'(<property\b[^>]*\bname="([^"]*)"[^>]*>)(.*?)(</property>)',
    re.S,
)
_VT_ELEM = re.compile(r"(<vt:([A-Za-z0-9]+)>)([^<]*)(</vt:\2>)", re.S)
_MEDIA_EXT = re.compile(r"\.(jpe?g|png|webp|avif|gif|bmp|tiff?)$", re.I)


def _xml_attr(value: str) -> str:
    """XML 属性值转义（& < > 之外还要处理引号）。"""
    return xml_escape(value or "").replace('"', "&quot;")


def _scrub_custom_props(xml: str, safe_author: str) -> tuple[str, list[str]]:
    """删掉 docProps/custom.xml 里命中的自定义属性。

    旧版只把值统一换成 "User"：非字符串类型会被写成 <vt:bool>User</vt:bool>
    这种非法内容（Word/Excel/PPT 一打开就报文档损坏），而且属性名
    name="OpenAI_Generated" / name="GPT_Model" 本身就是痕迹，留着没用。
    所以这里整条 <property> 删除，文档结构仍然合法。
    safe_author 仅在保留字符串属性值的场景使用（当前策略是不保留）。
    """
    hits = []

    def _repl(m: re.Match) -> str:
        name = m.group(2)
        if not _OFFICE_TRACE_PROP.search(name):
            return m.group(0)
        vt = _VT_ELEM.search(m.group(3))
        kind = vt.group(2) if vt else "空值"
        hits.append(f"docProps/custom.xml:{name}（{kind}，整条删除）")
        return ""

    return _CUSTOM_PROP.sub(_repl, xml), hits


def _strip_media_bytes(name: str, blob: bytes) -> tuple[bytes, list[str]]:
    """文档内嵌图片同样会带 EXIF / C2PA，按真实字节格式无损剥段。"""
    try:
        if blob[:2] == b"\xff\xd8":
            out, tags = strip_jpeg(blob)
            out, t2 = strip_jpeg(out)
            tags = tags + t2
        elif blob[:8] == b"\x89PNG\r\n\x1a\n":
            out, tags = strip_png(blob)
        elif blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
            out, tags = strip_webp(blob)
        else:
            return blob, []
    except Exception:
        return blob, []
    if not tags:
        return blob, []
    return out, [f"{name}:{t}" for t in tags]


def scrub_office(
    src: str,
    dst: str,
    author: str = "User",
    scrub_media: bool = True,
) -> dict:
    """改 core/app/custom 属性、正文与批注作者、内嵌图片元数据；安全 XML 转义并归一化 ZIP 时间戳。"""
    removed = []
    ext = os.path.splitext(src)[1].lower()
    safe_author = xml_escape(author or "")
    safe_attr = _xml_attr(author or "")
    app_name = _OFFICE_APP_NAME.get(ext, "Microsoft Office Word")

    with zipfile.ZipFile(src, "r") as zin:
        items = zin.infolist()
        blobs = {i.filename: zin.read(i.filename) for i in items}

    for member, tags in OFFICE_DROP:
        if member not in blobs:
            continue
        xml = blobs[member].decode("utf-8", "ignore")
        for tag in tags:
            pat = re.compile(
                f"(<{re.escape(tag)!s}(?:\\s[^>]*)?>)(.*?)(</{re.escape(tag)!s}>)",
                re.S,
            )
            if not pat.search(xml):
                continue
            if tag in ("dc:creator", "cp:lastModifiedBy"):
                xml = pat.sub(lambda m: m.group(1) + safe_author + m.group(3), xml)
            elif tag in ("dcterms:created", "dcterms:modified"):
                xml = pat.sub(
                    lambda m: m.group(1) + "2020-01-01T00:00:00Z" + m.group(3), xml
                )
            elif tag == "Application":
                xml = pat.sub(lambda m: m.group(1) + app_name + m.group(3), xml)
            elif tag == "AppVersion":
                xml = pat.sub(lambda m: m.group(1) + "16.0" + m.group(3), xml)
            else:
                xml = pat.sub("", xml)
            removed.append(f"{member}:{tag}")
        blobs[member] = xml.encode("utf-8")

    if "docProps/custom.xml" in blobs:
        xml, hits = _scrub_custom_props(
            blobs["docProps/custom.xml"].decode("utf-8", "ignore"), safe_author
        )
        if hits:
            removed.extend(hits)
            blobs["docProps/custom.xml"] = xml.encode("utf-8")

    for member in list(blobs):
        if not member.endswith(".xml") or not re.match(r"(word|ppt|xl)/", member):
            continue
        xml = blobs[member].decode("utf-8", "ignore")
        changed = False
        new, n = _OFFICE_AUTHOR_ATTR.subn(
            lambda m: m.group(1) + safe_attr + m.group(3), xml
        )
        if n:
            removed.append(f"{member}:作者属性×{n}")
            xml = new
            changed = True
        if member.startswith("word/"):
            new, nr = _OFFICE_RSID_ATTR.subn("", xml)
            if nr:
                removed.append(f"{member}:会话修订ID×{nr}")
                xml = new
                changed = True
            new, nd = _OFFICE_DATE_ATTR.subn(
                lambda m: m.group(1) + "2020-01-01T00:00:00Z" + m.group(3), xml
            )
            if nd:
                removed.append(f"{member}:修订时间戳×{nd}")
                xml = new
                changed = True
        if changed:
            blobs[member] = xml.encode("utf-8")

    for member in list(blobs):
        if not member.endswith(".xml") or not _is_comment_author_member(member):
            continue
        xml = blobs[member].decode("utf-8", "ignore")
        new, n1 = _OFFICE_NAME_ATTR.subn(
            lambda m: m.group(1) + safe_attr + m.group(3), xml
        )
        new, n2 = _OFFICE_AUTHOR_ELEM.subn(
            lambda m: m.group(1) + safe_author + m.group(4), new
        )
        if n1 or n2:
            removed.append(f"{member}:批注作者×{n1 + n2}")
            blobs[member] = new.encode("utf-8")

    media_cleaned = 0
    if scrub_media:
        for member in list(blobs):
            if "/media/" not in member or not _MEDIA_EXT.search(member):
                continue
            out, tags = _strip_media_bytes(member, blobs[member])
            if tags:
                blobs[member] = out
                removed.extend(tags)
                media_cleaned += 1

    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in items:
            zi = zipfile.ZipInfo(info.filename, date_time=(2020, 1, 1, 0, 0, 0))
            zi.compress_type = info.compress_type
            zi.external_attr = info.external_attr
            zout.writestr(zi, blobs[info.filename])

    return {
        "src": src,
        "dst": dst,
        "removed": list(dict.fromkeys(removed)) or ["（无）"],
        "media_cleaned": media_cleaned,
    }


# =============================================================================
# PDF Scrubbing (Compat Byte Scrubber + Deep pypdf Structural Scrubber v4.0.0)
# =============================================================================

PDF_TAGS = [
    b"Producer", b"Creator", b"Author", b"Title",
    b"Subject", b"Keywords", b"CreationDate", b"ModDate",
]
PDF_XMP_TAGS = [
    b"pdf:Producer", b"pdf:Keywords",
    b"xmp:CreatorTool", b"xmp:CreateDate", b"xmp:ModifyDate", b"xmp:MetadataDate",
    b"dc:creator", b"dc:title", b"dc:description",
    b"xmpMM:DocumentID", b"xmpMM:InstanceID",
]

_PDF_INFO_KEYS = (
    "/Producer", "/Creator", "/Author", "/Title",
    "/Subject", "/Keywords", "/CreationDate", "/ModDate",
)
_PDF_ANNOT_TRACE_KEYS = ("/T", "/Subj", "/CreationDate", "/M")

_XMP_SEQ_TAGS = (b"dc:creator", b"dc:title", b"dc:description")
_RDF_LI = re.compile(rb"(<rdf:li(?:\s[^>]*)?>)([^<]*)(</rdf:li>)")


def _pdf_blank_xmp_seq(data: bytes, removed: list[str]) -> bytes:
    """抹平 XMP 列表里的每一条 <rdf:li> 文本（等长空格，不动长度）。"""
    for tag in _XMP_SEQ_TAGS:
        block = re.compile(
            b"(<" + tag + rb"(?:\s[^>]*)?>)(.*?)(</" + tag + b">)", re.S
        )

        def _repl(m, _tag=tag):
            found = []

            def _li(mm):
                inner = mm.group(2)
                if inner.strip():
                    found.append(_tag.decode())
                return mm.group(1) + b" " * len(inner) + mm.group(3)

            new = _RDF_LI.sub(_li, m.group(2))
            removed.extend("XMP:" + f for f in found)
            return m.group(1) + new + m.group(3)

        data = block.sub(_repl, data)
    return data


def _pdf_blank_text(data: bytes, removed: list[str]) -> bytes:
    """等长空格覆盖：不动字节长度，保留括号 / 尖括号定界符与对象流内偏移。"""
    for tag in PDF_TAGS:
        pat_lit = re.compile(
            b"(/" + tag + rb"\s*\()((?:[^()\\]|\\.|(?:\((?:[^()\\]|\\.)*\)))*)(\))"
        )
        pat_hex = re.compile(b"(/" + tag + rb"\s*<)([0-9A-Fa-f\s]*)(>)")
        for p in (pat_lit, pat_hex):
            def _blank(m, _tag=tag):
                inner = m.group(2)
                if inner.strip():
                    removed.append(_tag.decode())
                return m.group(1) + b" " * len(inner) + m.group(3)

            data = p.sub(_blank, data)

    for xtag in PDF_XMP_TAGS:
        pat_xmp = re.compile(
            b"(<" + xtag + rb"(?:\s[^>]*)?>)([^<]*)(</" + xtag + b">)"
        )

        def _blank_xmp(m, _tag=xtag):
            inner = m.group(2)
            if inner.strip():
                removed.append("XMP:" + _tag.decode())
            return m.group(1) + b" " * len(inner) + m.group(3)

        data = pat_xmp.sub(_blank_xmp, data)

    for xtag in PDF_XMP_TAGS:
        pat_attr = re.compile(b"(" + xtag + rb"\s*=\s*)([\"'])([^\"']*)([\"'])")

        def _blank_attr(m, _tag=xtag):
            inner = m.group(3)
            if inner.strip():
                removed.append("XMP属性:" + _tag.decode())
            return m.group(1) + m.group(2) + b" " * len(inner) + m.group(4)

        data = pat_attr.sub(_blank_attr, data)

    data = _pdf_blank_xmp_seq(data, removed)
    return data


_FLATE_STREAM = re.compile(rb"(?<!end)stream\r?\n")


def _pdf_obj_head(data: bytes, pos: int) -> bytes:
    """stream 之前那一段对象字典（窗口开大一点，够判断 /Filter 就行）。"""
    start = data.rfind(b" obj", 0, pos)
    return data[max(0, start - 64):pos] if start >= 0 else data[max(0, pos - 512):pos]


def _pdf_stream_payload(data: bytes, start: int, end: int, head: bytes) -> bytes:
    """精确取出一条流的压缩字节。

    旧版用 raw.rstrip(b"\\r\\n")：zlib 流末尾 4 字节是 Adler-32 校验和，
    尾字节恰好是 0x0A / 0x0D 时（约 0.8% 概率）会把校验和一起削掉，
    解压必然报错，整条流就静默漏清理了。
    优先按字典里的 /Length N 切，取不到才只剥掉 endstream 前那一个换行。
    """
    m = re.search(rb"/Length\s+(\d+)", head)
    if m:
        n = int(m.group(1))
        if 0 < n <= end - start and not data[start + n:end].strip():
            return data[start:start + n]
    raw = data[start:end]
    for eol in (b"\r\n", b"\n", b"\r"):
        if raw.endswith(eol):
            return raw[:-len(eol)]
    return raw


def _pdf_stream_skip(head: bytes) -> bool:
    """这条流能不能碰。

    · 不是 FlateDecode 的（DCT/JPX/加密流）解不开，别动；
    · 带 /DecodeParms（PNG Predictor 之类）的解出来不是明文 PDF 语法，
      正则一旦命中并改写，会把整段流彻底改坏；
    · 带 /Crypt 的更不用说。
    """
    if b"FlateDecode" not in head:
        return True
    return b"/DecodeParms" in head or b"/Crypt" in head


def _pdf_field_tags(data: bytes) -> list[str]:
    """只认「键还在、值非空」的情况：被等长空格覆盖过的字段不该再算痕迹。"""
    tags = []
    for tag in PDF_TAGS:
        if (
            re.search(b"/" + tag + rb"\s*\(\s*[^)\s]", data)
            or re.search(b"/" + tag + rb"\s*<\s*[0-9A-Fa-f]", data)
        ):
            tags.append(tag.decode())
    for xtag in PDF_XMP_TAGS:
        if (
            re.search(b"<" + xtag + rb"[^>]*>\s*[^<\s]", data)
            or re.search(b"" + xtag + rb"\s*=\s*[\"']\s*[^\"'\s]", data)
        ):
            tags.append("XMP:" + xtag.decode())
    return tags


def _pdf_stream_tags(dec: bytes) -> list[str]:
    return _pdf_field_tags(dec)


def _pdf_flate_clean(data: bytes, removed: list[str]) -> bytes:
    """处理压缩对象流（ObjStm）与压缩 XMP。

    解压 → 等长覆盖 → 重压缩 → 用空格补齐回原始长度。
    因为物理长度和偏移一个字节都没变，xref 依旧有效；
    重压反而更长（原文件用了更强的压缩器）时直接跳过那一条，绝不写坏文件。
    """
    out = bytearray(data)
    for m in _FLATE_STREAM.finditer(data):
        start = m.end()
        end = data.find(b"endstream", start)
        if end < 0:
            continue
        head = _pdf_obj_head(data, m.start())
        if _pdf_stream_skip(head):
            continue
        raw = _pdf_stream_payload(data, start, end, head)
        if not raw:
            continue
        try:
            dec = zlib.decompress(raw)
        except zlib.error:
            continue
        tags = []
        new = _pdf_blank_text(dec, tags)
        if new == dec:
            continue
        comp = b""
        for level in (9, 8, 7, 6, 5):
            cand = zlib.compress(new, level)
            if len(cand) <= len(raw):
                comp = cand
                break
        if not comp:
            removed.append("有条压缩流重压后更长，已跳过（保持原样）")
            continue
        out[start:start + len(raw)] = comp + b" " * (len(raw) - len(comp))
        removed.extend("压缩流:" + t for t in tags)
    return bytes(out)


def _scrub_pdf_compat(src: str, dst: str) -> dict:
    """兼容模式：等长空白覆盖信息字典 / XMP，并解开未带 DecodeParms 的压缩对象流。"""
    with open(src, "rb") as f:
        data = f.read()
    removed: list[str] = []
    data = _pdf_blank_text(data, removed)
    data = _pdf_flate_clean(data, removed)
    with open(dst, "wb") as f:
        f.write(data)
    return {
        "src": src,
        "dst": dst,
        "bytes_in": os.path.getsize(src),
        "bytes_out": len(data),
        "removed": sorted(set(removed)) or ["（无）"],
        "engine": "compat-byte",
        "images_scrubbed": 0,
    }


def _pdf_filter_is_dct(filt) -> bool:
    if filt is None:
        return False
    if hasattr(filt, "get_object"):
        filt = filt.get_object()
    if str(filt) == "/DCTDecode":
        return True
    if isinstance(filt, (list, tuple)):
        return len(filt) == 1 and str(filt[0]) == "/DCTDecode"
    return False


def _pdf_del_key(container, key: str, writer=None) -> bool:
    """删除字典键；若指向 writer 中的间接元数据对象，同时清掉该孤立对象避免残留字节。"""
    from pypdf.generic import IndirectObject, NameObject

    if key not in container:
        return False
    raw_ref = container.raw_get(key) if hasattr(container, "raw_get") else None
    del container[NameObject(key)]
    if writer is not None and isinstance(raw_ref, IndirectObject):
        idx = raw_ref.idnum - 1
        objs = getattr(writer, "_objects", None)
        if isinstance(objs, list) and 0 <= idx < len(objs):
            target = objs[idx]
            if target is not None and isinstance(getattr(target, "_data", None), (bytes, bytearray)):
                target._data = b""
            objs[idx] = None
    return True


def _scrub_pdf_xobjects(resources, removed: list[str], visited: set[int], writer=None) -> int:
    """递归扫描页面/Form XObject 中的 JPEG 图像流并就地剥离元数据段。"""
    from pypdf.generic import DictionaryObject, NameObject, NumberObject

    if resources is None:
        return 0
    if hasattr(resources, "get_object"):
        resources = resources.get_object()
    if not isinstance(resources, DictionaryObject):
        return 0
    xobjs = resources.get("/XObject")
    if xobjs is None:
        return 0
    if hasattr(xobjs, "get_object"):
        xobjs = xobjs.get_object()
    if not isinstance(xobjs, DictionaryObject):
        return 0

    scrubbed = 0
    for _name, ref in list(xobjs.items()):
        obj = ref.get_object() if hasattr(ref, "get_object") else ref
        obj_id = id(obj)
        if obj_id in visited:
            continue
        visited.add(obj_id)
        if not isinstance(obj, DictionaryObject):
            continue

        subtype = str(obj.get("/Subtype", ""))
        if subtype == "/Image":
            if _pdf_del_key(obj, "/Metadata", writer):
                removed.append("内嵌图片:XMP(/Metadata)")
            if _pdf_filter_is_dct(obj.get("/Filter")):
                raw_stream = getattr(obj, "_data", None)
                if isinstance(raw_stream, (bytes, bytearray)) and bytes(raw_stream[:2]) == b"\xff\xd8":
                    try:
                        cleaned, segs = strip_jpeg(bytes(raw_stream))
                        cleaned, segs2 = strip_jpeg(cleaned)
                        all_segs = segs + segs2
                        if all_segs:
                            obj._data = cleaned
                            obj[NameObject("/Length")] = NumberObject(len(cleaned))
                            if hasattr(obj, "decoded_self"):
                                obj.decoded_self = None
                            scrubbed += 1
                            for s in dict.fromkeys(all_segs):
                                removed.append(f"内嵌JPEG:{s}")
                    except Exception:
                        pass
        elif subtype == "/Form":
            if _pdf_del_key(obj, "/Metadata", writer):
                removed.append("Form:XMP(/Metadata)")
            scrubbed += _scrub_pdf_xobjects(obj.get("/Resources"), removed, visited, writer)
    return scrubbed


def scrub_pdf_deep(src: str, dst: str, scrub_images: bool = True) -> dict:
    """pypdf 结构级深度清理：重建 xref 丢弃增量历史、清 /Info 与 XMP、清批注作者并剥离内嵌 JPEG 元数据。"""
    bytes_in = os.path.getsize(src)
    try:
        from pypdf import PdfReader, PdfWriter
        from pypdf.generic import DictionaryObject, NameObject
    except Exception as e:
        res = _scrub_pdf_compat(src, dst)
        note = f"pypdf 不可用({e})，已回退兼容字节清理模式"
        res["removed"] = ([note] + [x for x in res["removed"] if x != "（无）"]) or [note]
        return res

    try:
        reader = PdfReader(src)
        if reader.is_encrypted:
            try:
                dec_ok = reader.decrypt("")
            except Exception:
                dec_ok = 0
            if not dec_ok:
                res = _scrub_pdf_compat(src, dst)
                note = "PDF 含密码加密，已回退兼容字节清理模式"
                res["removed"] = [note] + [x for x in res["removed"] if x != "（无）"]
                return res

        removed: list[str] = []

        # Record source /Info fields before wiping
        try:
            src_meta = reader.metadata
            if src_meta:
                for k, v in src_meta.items():
                    if str(v or "").strip():
                        removed.append(f"信息字典:{str(k).lstrip('/')}")
        except Exception:
            pass

        # Record source root /Metadata & /PieceInfo
        try:
            src_root = reader.root_object
            if src_root and "/Metadata" in src_root:
                removed.append("XMP:/Metadata(文档级)")
            if src_root and "/PieceInfo" in src_root:
                removed.append("文档:/PieceInfo")
        except Exception:
            pass

        # Clone all pages into a fresh PdfWriter (drops incremental update history & rebuilds xref).
        # Strip page-level /Metadata & /PieceInfo before cloning so no orphan XMP object is copied!
        writer = PdfWriter()
        for page in reader.pages:
            if "/Metadata" in page:
                del page[NameObject("/Metadata")]
                removed.append("XMP:/Metadata(页面级)")
            if "/PieceInfo" in page:
                del page[NameObject("/PieceInfo")]
                removed.append("页面:/PieceInfo")
            writer.add_page(page)

        # Wipe /Info dictionary completely (including pypdf default /Producer)
        writer.add_metadata({})
        if writer._info is not None:
            for k in list(_PDF_INFO_KEYS) + list(writer._info.keys()):
                if k in writer._info:
                    del writer._info[k]
            writer._info = None

        # Remove root-level /Metadata and /PieceInfo if present
        if _pdf_del_key(writer._root_object, "/Metadata", writer):
            if "XMP:/Metadata(文档级)" not in removed:
                removed.append("XMP:/Metadata(文档级)")
        _pdf_del_key(writer._root_object, "/PieceInfo", writer)

        # Scrub every page: page /Metadata, /PieceInfo, /Annots trace fields, embedded JPEG XObjects
        images_scrubbed = 0
        visited_xobjs: set[int] = set()
        for page in writer.pages:
            if _pdf_del_key(page, "/Metadata", writer):
                removed.append("XMP:/Metadata(页面级)")
            if _pdf_del_key(page, "/PieceInfo", writer):
                removed.append("页面:/PieceInfo")

            annots = page.get("/Annots")
            if annots is not None:
                if hasattr(annots, "get_object"):
                    annots = annots.get_object()
                if isinstance(annots, list):
                    for aref in annots:
                        aobj = aref.get_object() if hasattr(aref, "get_object") else aref
                        if not isinstance(aobj, DictionaryObject):
                            continue
                        for akey in _PDF_ANNOT_TRACE_KEYS:
                            if akey in aobj:
                                val = str(aobj[akey] or "").strip()
                                del aobj[NameObject(akey)]
                                if val:
                                    removed.append(f"批注:{akey.lstrip('/')}")

            if scrub_images:
                images_scrubbed += _scrub_pdf_xobjects(
                    page.get("/Resources"), removed, visited_xobjs, writer
                )

        with open(dst, "wb") as f:
            writer.write(f)

        return {
            "src": src,
            "dst": dst,
            "bytes_in": bytes_in,
            "bytes_out": os.path.getsize(dst),
            "removed": list(dict.fromkeys(removed)) or ["（无）"],
            "engine": "pypdf-deep",
            "images_scrubbed": images_scrubbed,
        }
    except Exception as e:
        res = _scrub_pdf_compat(src, dst)
        note = f"pypdf 深度清理异常({e})，已回退兼容字节清理模式"
        res["removed"] = [note] + [x for x in res["removed"] if x != "（无）"]
        return res


def scrub_pdf(
    src: str,
    dst: str,
    mode: str = "deep",
    scrub_images: bool = True,
) -> dict:
    """清理 PDF 元数据。默认 mode='deep' 走 pypdf 结构重建；mode='compat' 走等长字节覆盖。"""
    if (mode or "deep").strip().lower() == "compat":
        return _scrub_pdf_compat(src, dst)
    return scrub_pdf_deep(src, dst, scrub_images=scrub_images)


def _pdf_compressed_tags(data: bytes) -> list[str]:
    hits = []
    for m in _FLATE_STREAM.finditer(data):
        start = m.end()
        end = data.find(b"endstream", start)
        if end < 0:
            continue
        head = _pdf_obj_head(data, m.start())
        if _pdf_stream_skip(head):
            continue
        try:
            dec = zlib.decompress(_pdf_stream_payload(data, start, end, head))
        except zlib.error:
            continue
        hits.extend(_pdf_stream_tags(dec))
    return sorted(set(hits))


def _inspect_pdf_pypdf(src: str) -> list[str]:
    """借助 pypdf 探测 PDF 压缩对象流(/DecodeParms)中的 /Info、XMP、批注痕迹及内嵌 JPEG 元数据。"""
    findings: list[str] = []
    try:
        from pypdf import PdfReader
        from pypdf.generic import DictionaryObject

        reader = PdfReader(src)
        if reader.is_encrypted:
            try:
                if not reader.decrypt(""):
                    return findings
            except Exception:
                return findings

        meta = reader.metadata
        if meta:
            for k, v in meta.items():
                sval = str(v or "").strip()
                if sval:
                    tag = str(k).lstrip("/")
                    findings.append(f"PDF 信息字典: {tag}")
                    sw = _find_all(sval.encode("utf-8", "ignore"), AI_SOFTWARE)
                    if sw:
                        findings.append("AI 软件指纹: " + ", ".join(sw))

        root = reader.root_object
        if root and "/Metadata" in root:
            findings.append("PDF XMP: /Metadata")
            try:
                xobj = root["/Metadata"].get_object()
                xraw = xobj.get_data() if hasattr(xobj, "get_data") else getattr(xobj, "_data", b"")
                if isinstance(xraw, bytes) and xraw:
                    sw = _find_all(xraw, AI_SOFTWARE)
                    if sw:
                        findings.append("AI 软件指纹: " + ", ".join(sw))
            except Exception:
                pass

        visited: set[int] = set()
        annot_fields: set[str] = set()
        img_meta_tags: set[str] = set()

        def _walk_xobjs(resources) -> None:
            if resources is None:
                return
            if hasattr(resources, "get_object"):
                resources = resources.get_object()
            if not isinstance(resources, DictionaryObject):
                return
            xobjs = resources.get("/XObject")
            if xobjs is None:
                return
            if hasattr(xobjs, "get_object"):
                xobjs = xobjs.get_object()
            if not isinstance(xobjs, DictionaryObject):
                return
            for _n, ref in xobjs.items():
                obj = ref.get_object() if hasattr(ref, "get_object") else ref
                oid = id(obj)
                if oid in visited or not isinstance(obj, DictionaryObject):
                    continue
                visited.add(oid)
                st = str(obj.get("/Subtype", ""))
                if st == "/Image":
                    if "/Metadata" in obj:
                        img_meta_tags.add("XMP")
                    if _pdf_filter_is_dct(obj.get("/Filter")):
                        raw_s = getattr(obj, "_data", None)
                        if isinstance(raw_s, (bytes, bytearray)) and bytes(raw_s[:2]) == b"\xff\xd8":
                            kinds = _image_meta_kinds(bytes(raw_s))
                            img_meta_tags.update(kinds)
                            sw = _find_all(image_meta_blobs(bytes(raw_s)), AI_SOFTWARE)
                            if sw:
                                findings.append("AI 软件指纹: " + ", ".join(sw))
                elif st == "/Form":
                    _walk_xobjs(obj.get("/Resources"))

        for page in reader.pages:
            if "/Metadata" in page:
                findings.append("PDF 页面 XMP: /Metadata")
            annots = page.get("/Annots")
            if annots is not None:
                if hasattr(annots, "get_object"):
                    annots = annots.get_object()
                if isinstance(annots, list):
                    for aref in annots:
                        aobj = aref.get_object() if hasattr(aref, "get_object") else aref
                        if not isinstance(aobj, DictionaryObject):
                            continue
                        for akey in _PDF_ANNOT_TRACE_KEYS:
                            if akey in aobj and str(aobj[akey] or "").strip():
                                annot_fields.add(akey.lstrip("/"))
            _walk_xobjs(page.get("/Resources"))

        if annot_fields:
            findings.append("PDF 批注作者/时间字段: " + ", ".join(sorted(annot_fields)))
        if img_meta_tags:
            findings.append("PDF 内嵌图片元数据: " + ", ".join(sorted(img_meta_tags)))
    except Exception:
        pass
    return findings


def _image_meta_kinds(blob: bytes) -> list[str]:
    """按段名判断一张内嵌图片带哪些元数据。

    旧版只搜 'Exif|<x:xmpmeta' 这几个字节串，只带 PNG tEXt / iTXt 的 AI 配图
    （Midjourney、Canva 导出的最常见形态）会被判成「干净」而漏掉。
    """
    kinds = []
    try:
        if blob[:2] == b"\xff\xd8":
            names = {
                0xE1: "APP1",
                0xEB: "APP11",
                0xEC: "APP12",
                0xED: "APP13",
                0xFE: "COM",
            }
            for marker, _payload in _jpeg_segments(blob):
                if marker in names:
                    kinds.append(names[marker])
        elif blob[:8] == b"\x89PNG\r\n\x1a\n":
            i, n = 8, len(blob)
            while i + 12 <= n:
                length = struct.unpack(">I", blob[i:i + 4])[0]
                ctype = blob[i + 4:i + 8]
                end = i + 12 + length
                if end > n:
                    break
                if ctype in PNG_DROP:
                    kinds.append(ctype.decode("latin-1"))
                i = end
                if ctype == b"IEND":
                    break
        elif blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
            i, n = 12, len(blob)
            while i + 8 <= n:
                fourcc = blob[i:i + 4]
                size = struct.unpack("<I", blob[i + 4:i + 8])[0]
                if fourcc in (b"EXIF", b"XMP ", b"C2PA", b"JUMB"):
                    kinds.append(fourcc.decode("latin-1").strip())
                i += 8 + size + (size & 1)
    except Exception:
        return sorted(set(kinds))
    return sorted(set(kinds))


def inspect(src: str) -> dict:
    ext = os.path.splitext(src)[1].lower()
    with open(src, "rb") as f:
        raw = f.read()
    info = {"file": src, "size": len(raw), "findings": []}
    is_image = ext in IMG_EXTS
    probe = image_meta_blobs(raw) if is_image else raw
    hits = _find_all(probe, AI_SOFTWARE)
    if hits:
        info["findings"].append("AI 软件指纹: " + ", ".join(hits))
    src_hits = _find_all(probe, ["trainedAlgorithmicMedia"])
    if src_hits:
        info["findings"].append("C2PA/IPTC AI 来源标记: trainedAlgorithmicMedia")
    if b"jumb" in probe.lower() or b"cabx" in probe.lower():
        info["findings"].append("检测到 C2PA 清单容器 (JUMBF)")

    if ext in (".jpg", ".jpeg"):
        try:
            segs = _jpeg_segments(raw)
            names = {
                0xE1: "APP1",
                0xEB: "APP11",
                0xEC: "APP12",
                0xED: "APP13",
                0xFE: "COM",
            }
            found = [names[m] for m, _ in segs if m in names]
            if found:
                info["findings"].append(
                    "JPEG 元数据段: " + ", ".join(sorted(set(found)))
                )
        except Exception:
            pass
    elif ext == ".png":
        for kind in _image_meta_kinds(raw):
            info["findings"].append("PNG chunk: " + kind)
    elif ext == ".webp":
        for kind in _image_meta_kinds(raw):
            info["findings"].append("WebP chunk: " + kind)
    elif ext in (".avif", ".tif", ".tiff", ".bmp", ".gif"):
        detail = inspect_image_detail(raw, os.path.basename(src))
        if detail["segments"]:
            info["findings"].append(
                f"{detail['format']} 元数据段: " + ", ".join(detail["segments"])
            )
        for item in detail["privacy_items"]:
            info["findings"].append(f"{item['key']} = {item['value']}")
    elif ext == ".pdf":
        for tag in _pdf_field_tags(raw):
            if tag.startswith("XMP:"):
                info["findings"].append("PDF XMP: " + tag[4:])
            else:
                info["findings"].append("PDF 信息字典: " + tag)
        comp = _pdf_compressed_tags(raw)
        if comp:
            info["findings"].append("PDF 压缩流里的元数据: " + ", ".join(comp))
        for pf in _inspect_pdf_pypdf(src):
            info["findings"].append(pf)
    elif ext in (".docx", ".xlsx", ".pptx"):
        try:
            with zipfile.ZipFile(src) as z:
                names = z.namelist()
                if "docProps/core.xml" in names:
                    core = z.read("docProps/core.xml").decode("utf-8", "ignore")
                    for tag in ("creator", "lastModifiedBy", "description"):
                        m = re.search(r"<[^>]*%s[^>]*>([^<]+)<" % tag, core)
                        if m and m.group(1).strip():
                            info["findings"].append(
                                f"属性 {tag} = {html_unescape(m.group(1).strip())}"
                            )
                if "docProps/app.xml" in names:
                    app = z.read("docProps/app.xml").decode("utf-8", "ignore")
                    for tag, label in (("Application", "生成器"), ("Company", "公司")):
                        m = re.search(r"<%s>([^<]+)<" % tag, app)
                        if m and m.group(1).strip():
                            info["findings"].append(
                                f"{label} = {html_unescape(m.group(1).strip())}"
                            )
                if "docProps/custom.xml" in names:
                    custom = z.read("docProps/custom.xml").decode("utf-8", "ignore")
                    for mm in re.finditer(
                        r'<property\b[^>]*\bname="([^"]*)"[^>]*>\s*<vt:[A-Za-z0-9]+>([^<]*)</vt:',
                        custom,
                    ):
                        if not _OFFICE_TRACE_PROP.search(mm.group(1)):
                            continue
                        val = html_unescape(mm.group(2).strip())
                        info["findings"].append(
                            f"自定义属性 {mm.group(1)}" + (f" = {val}" if val else "")
                        )
                for member in names:
                    if not member.endswith(".xml") or not re.match(
                        r"(word|ppt|xl)/", member
                    ):
                        continue
                    body = z.read(member).decode("utf-8", "ignore")
                    found = {
                        html_unescape(mm.group(2).strip())
                        for mm in _OFFICE_AUTHOR_ATTR.finditer(body)
                    }
                    found.discard("")
                    if found:
                        info["findings"].append(
                            f"{member} 作者属性 = " + "、".join(sorted(found)[:3])
                        )
                for member in names:
                    if not member.endswith(".xml") or not _is_comment_author_member(
                        member
                    ):
                        continue
                    body = z.read(member).decode("utf-8", "ignore")
                    found = {
                        html_unescape(mm.group(2).strip())
                        for mm in _OFFICE_NAME_ATTR.finditer(body)
                    }
                    found |= {
                        html_unescape(mm.group(3).strip())
                        for mm in _OFFICE_AUTHOR_ELEM.finditer(body)
                    }
                    found.discard("")
                    if found:
                        info["findings"].append(
                            f"{member} 批注作者 = " + "、".join(sorted(found)[:3])
                        )
                for member in names:
                    if "/media/" not in member or not _MEDIA_EXT.search(member):
                        continue
                    blob = z.read(member)
                    kinds = _image_meta_kinds(blob)
                    if kinds:
                        info["findings"].append(
                            f"内嵌图片 {member} 带元数据(" + ",".join(kinds) + ")"
                        )
                    elif re.search(
                        rb"trainedAlgorithmicMedia|<x:xmpmeta",
                        image_meta_blobs(blob),
                        re.I,
                    ):
                        info["findings"].append(f"内嵌图片 {member} 带元数据")
        except Exception:
            pass

    info["findings"] = list(dict.fromkeys(info["findings"]))
    info["clean"] = not info["findings"]
    if not info["findings"]:
        info["findings"] = ["未发现明显痕迹（仍可能含不可见水印）"]
    return info
