"""
LLM 深度改写模块（纯标准库实现，零第三方依赖）。

支持任意 OpenAI 兼容接口（本地 Ollama / LM Studio、DeepSeek、OpenAI 及中转站）：
  · 预设与配置持久化（存储在 settings.json["llm"]，对外严格脱敏 API Key）
  · 接口连通性检测与模型列表探测（/models 不可用时自动回退最小 /chat/completions 探测）
  · 按空行分段智能分块，完整跳过 Markdown 标题 / 表格 / 围栏代码块
  · 可选先跑本地规则降痕引擎 + 零宽水印清理，再走大模型深度改写
  · 改写后自动核对数字、百分比、年份、引用标记与 URL 是否丢失
"""
from __future__ import annotations

import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import custom, score, textops

LLM_PRESETS: dict[str, dict[str, Any]] = {
    "ollama": {
        "label": "Ollama 本地离线",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:7b",
        "api_key": "ollama",
        "offline": True,
    },
    "lmstudio": {
        "label": "LM Studio 本地离线",
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "local-model",
        "api_key": "lm-studio",
        "offline": True,
    },
    "deepseek": {
        "label": "DeepSeek API",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "api_key": "",
        "offline": False,
    },
    "openai": {
        "label": "OpenAI / 兼容中转",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "api_key": "",
        "offline": False,
    },
    "custom": {
        "label": "自定义接口",
        "base_url": "",
        "model": "",
        "api_key": "",
        "offline": False,
    },
}

DEFAULT_PROVIDER = "ollama"
DEFAULT_TEMPERATURE = 0.7
DEFAULT_TIMEOUT = 60
MAX_CHUNK_CHARS = 1400

_STYLE_PROMPTS: dict[str, str] = {
    "academic": (
        "目标文体：学术论文。保持客观严谨、逻辑连贯与专业术语准确，"
        "去掉空泛套话和机械过渡词，让句式长短错落、更像研究者亲手撰写的论述。"
    ),
    "official": (
        "目标文体：公文材料。保持庄重平实、条理清晰、直陈事实与举措，"
        "去掉空洞的 AI 套话与生硬排比，避免口语化或夸张修饰。"
    ),
    "blog": (
        "目标文体：博客专栏。保持自然流畅、有作者感与呼吸感，"
        "适度使用长短句交替，像真人作者面对读者娓娓道来，不要端着说教。"
    ),
    "plain": (
        "目标文体：平实日常。用朴素、直白、自然的汉语表达，"
        "去掉过度书面化的衔接词与 AI 腔调，像真人随手写出的文字。"
    ),
}

_STRENGTH_PROMPTS: dict[int, str] = {
    1: (
        "改写强度：轻度微调（1/3）。尽量保留原句骨架与大部分措辞，"
        "只替换生硬的 AI 模板表达、精简冗余连接词，微调个别别扭句段。"
    ),
    2: (
        "改写强度：适度重构句式（2/3）。严格保留原意，主动拆分过长逗号链、"
        "合并过碎的句子，自然调整语序与衔接方式，拉开长短句节奏。"
    ),
    3: (
        "改写强度：深度重写节奏（3/3）。完整保留全部事实、论点与逻辑主线，"
        "从真人写作视角重新组织表述方式与行文节奏，彻底打破机器生成的匀称感。"
    ),
}

_URL_RE = re.compile(r"https?://[^\s<>\"'）)\]}，。；！？]+")
_CITE_BRACKET_RE = re.compile(r"\[\d+\]")
_CITE_YEAR_RE = re.compile(r"[（(]\d{4}[)）]")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?%?")
_SENT_BREAK_RE = re.compile(r"(?<=[。！？；!?])")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_HEADING_RE = re.compile(r"^\s*#{1,6}(?:\s|$)")
_TABLE_LINE_RE = re.compile(r"^\s*\|")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")

_PREAMBLE_RE = re.compile(
    r"^(?:"
    r"(?:好的|当然|没问题|明白了)[，,。！!\s]*"
    r")?"
    r"(?:(?:以下|下面|这)(?:是|为)[^\n]{0,40}?(?:改写|重写|润色|修改|优化|处理|版本|内容|文本|结果)[^\n]{0,20}?[：:]"
    r"|(?:改写|重写|润色|修改|优化)(?:后|完成)(?:的)?(?:内容|文本|版本|结果)?[^\n]{0,16}?[：:]"
    r"|(?:Sure|Certainly|Here(?:'s| is))[^\n]{0,60}?(?:rewritten|revised|edited|updated|polished)[^\n]{0,20}?:)"
    r"[ \t]*\n+",
    re.IGNORECASE,
)

_TRAILER_NOTE_RE = re.compile(
    r"\n{2,}(?:（注[：:]|\(注[：:]|注[：:]|说明[：:]|Note:)[^\n]*(?:\n[^\n]*){0,4}$",
    re.IGNORECASE,
)


def _clamp_float(val: Any, lo: float, hi: float, default: float) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if num != num:  # NaN
        return default
    return max(lo, min(hi, num))


def _clamp_int(val: Any, lo: int, hi: int, default: int) -> int:
    try:
        num = int(float(val))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, num))


def _is_masked_key(val: str) -> bool:
    s = (val or "").strip()
    if not s:
        return False
    return "****" in s or "••••" in s or set(s) <= {"*", "•"}


def _mask_secret(key: str) -> str:
    s = (key or "").strip()
    if not s:
        return ""
    if len(s) <= 4:
        return "****"
    if len(s) <= 8:
        return s[:2] + "****"
    return f"{s[:4]}****{s[-4:]}"


def mask_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """返回脱敏后的配置副本，绝不泄漏原始 api_key。"""
    out = dict(cfg or {})
    if "api_key" in out:
        raw_key = str(out.pop("api_key") or "").strip()
        if _is_masked_key(raw_key):
            out["api_key_masked"] = raw_key
            out["has_api_key"] = True
        else:
            out["api_key_masked"] = _mask_secret(raw_key)
            out["has_api_key"] = bool(raw_key)
    else:
        masked = str(out.get("api_key_masked") or "").strip()
        out["api_key_masked"] = masked
        out["has_api_key"] = bool(out.get("has_api_key", bool(masked)))
    return out


def _default_config(provider: str = DEFAULT_PROVIDER) -> dict[str, Any]:
    prov = provider if provider in LLM_PRESETS else DEFAULT_PROVIDER
    preset = LLM_PRESETS[prov]
    return {
        "provider": prov,
        "base_url": str(preset["base_url"]),
        "model": str(preset["model"]),
        "api_key": str(preset["api_key"]),
        "temperature": DEFAULT_TEMPERATURE,
        "timeout": DEFAULT_TIMEOUT,
    }


def _merge_config(base: dict[str, Any], patch: dict[str, Any] | None) -> dict[str, Any]:
    """将传入配置安全合并到已有配置上，保留未改动的 api_key。"""
    merged = _default_config(str(base.get("provider") or DEFAULT_PROVIDER))
    for k in ("base_url", "model", "api_key"):
        if k in base and base[k] is not None:
            merged[k] = str(base[k]).strip()
    merged["temperature"] = _clamp_float(
        base.get("temperature"), 0.0, 2.0, DEFAULT_TEMPERATURE
    )
    merged["timeout"] = _clamp_int(base.get("timeout"), 5, 600, DEFAULT_TIMEOUT)

    if not patch or not isinstance(patch, dict):
        return merged

    prev_provider = merged["provider"]
    raw_provider = str(patch.get("provider") or "").strip()
    if raw_provider in LLM_PRESETS:
        provider = raw_provider
    else:
        provider = prev_provider
    provider_changed = provider != prev_provider
    preset = LLM_PRESETS[provider]
    merged["provider"] = provider

    if "base_url" in patch and patch["base_url"] is not None:
        merged["base_url"] = str(patch["base_url"]).strip()
    elif provider_changed:
        merged["base_url"] = str(preset["base_url"])

    if "model" in patch and patch["model"] is not None:
        merged["model"] = str(patch["model"]).strip()
    elif provider_changed:
        merged["model"] = str(preset["model"])

    keep_saved = patch.get("keep_saved_key")
    clear_key = bool(patch.get("clear_api_key"))
    if clear_key:
        merged["api_key"] = ""
    elif "api_key" in patch and patch["api_key"] is not None:
        raw_key = str(patch["api_key"]).strip()
        if raw_key and not _is_masked_key(raw_key):
            merged["api_key"] = raw_key
        elif _is_masked_key(raw_key):
            # 脱敏回显串不覆盖已保存的真实密钥
            pass
        else:
            # 传入空字符串
            if keep_saved is False:
                merged["api_key"] = ""
            elif keep_saved is True:
                pass
            elif provider_changed:
                merged["api_key"] = str(preset["api_key"])
            else:
                # 同服务商下前端密码框留空时保留已保存密钥
                pass
    elif provider_changed and keep_saved is not True:
        merged["api_key"] = str(preset["api_key"])

    if "temperature" in patch and patch["temperature"] is not None:
        merged["temperature"] = _clamp_float(
            patch["temperature"], 0.0, 2.0, merged["temperature"]
        )
    if "timeout" in patch and patch["timeout"] is not None:
        merged["timeout"] = _clamp_int(patch["timeout"], 5, 600, merged["timeout"])

    return merged


def get_llm_config() -> dict[str, Any]:
    """读取 settings.json 中的 llm 配置并补齐安全默认值（包含完整 api_key）。"""
    settings = custom.load_settings()
    raw = settings.get("llm")
    if not isinstance(raw, dict):
        return _default_config(DEFAULT_PROVIDER)
    return _merge_config(_default_config(str(raw.get("provider") or DEFAULT_PROVIDER)), raw)


def save_llm_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """保存 llm 配置到 settings.json["llm"]，返回合并后的配置字典。"""
    current = get_llm_config()
    updated = _merge_config(current, cfg)
    settings = custom.load_settings()
    settings["llm"] = updated
    custom.save_settings(settings)
    return dict(updated)


def _normalize_base_url(base_url: str) -> str:
    url = (base_url or "").strip().rstrip("/")
    if url.lower().endswith("/chat/completions"):
        url = url[: -len("/chat/completions")].rstrip("/")
    return url


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host in ("127.0.0.1", "localhost", "::1", "0.0.0.0")


def _extract_error_message(body_text: str, status: int) -> str:
    text = (body_text or "").strip()
    if text:
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                err = obj.get("error")
                if isinstance(err, dict) and err.get("message"):
                    return f"HTTP {status}: {err['message']}"
                if isinstance(err, str) and err:
                    return f"HTTP {status}: {err}"
                if obj.get("message"):
                    return f"HTTP {status}: {obj['message']}"
                if obj.get("detail"):
                    return f"HTTP {status}: {obj['detail']}"
        except Exception:
            pass
        snippet = text.replace("\r", " ").replace("\n", " ")[:240]
        return f"HTTP {status}: {snippet}"
    return f"HTTP {status}"


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    api_key: str = "",
    timeout: int = DEFAULT_TIMEOUT,
) -> tuple[int, Any, str]:
    """发送 HTTP JSON 请求，返回 (status_code, parsed_json_or_None, error_msg)。"""
    headers = {
        "Accept": "application/json",
        "User-Agent": "PureTrace/4.0.0",
    }
    data_bytes: bytes | None = None
    if payload is not None:
        data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)

    # 本地离线服务强制绕过系统代理，避免 Windows 代理工具劫持 127.0.0.1 导致 502
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if _is_loopback_url(url)
        else urllib.request.build_opener()
    )

    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read().decode("utf-8", errors="replace")
        try:
            return status, json.loads(raw), ""
        except json.JSONDecodeError as e:
            return status, None, f"接口返回了非 JSON 内容: {e}"
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return e.code, None, _extract_error_message(body, e.code)
    except urllib.error.URLError as e:
        reason = e.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return 0, None, f"请求超时（超过 {timeout} 秒）"
        return 0, None, f"无法连接接口：{reason}"
    except (TimeoutError, socket.timeout):
        return 0, None, f"请求超时（超过 {timeout} 秒）"
    except OSError as e:
        return 0, None, f"网络异常：{e}"


def _extract_models(data: Any) -> list[str]:
    if not isinstance(data, dict):
        return []
    models: list[str] = []
    if isinstance(data.get("data"), list):
        for item in data["data"]:
            if isinstance(item, dict) and item.get("id"):
                models.append(str(item["id"]))
            elif isinstance(item, str) and item:
                models.append(item)
    elif isinstance(data.get("models"), list):
        for item in data["models"]:
            if isinstance(item, dict):
                name = item.get("id") or item.get("name") or item.get("model")
                if name:
                    models.append(str(name))
            elif isinstance(item, str) and item:
                models.append(item)
    return models


def test_connection(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """检测 OpenAI 兼容接口连通性并拉取可用模型列表。"""
    effective = _merge_config(get_llm_config(), cfg)
    base_url = _normalize_base_url(effective.get("base_url", ""))
    api_key = effective.get("api_key", "")
    model = effective.get("model", "")
    timeout = min(_clamp_int(effective.get("timeout"), 5, 600, DEFAULT_TIMEOUT), 25)

    if not base_url:
        return {
            "ok": False,
            "models": [],
            "latency_ms": 0,
            "error": "请先填写接口地址 (Base URL)",
            "base_url": "",
        }
    if not base_url.lower().startswith(("http://", "https://")):
        return {
            "ok": False,
            "models": [],
            "latency_ms": 0,
            "error": "接口地址必须以 http:// 或 https:// 开头",
            "base_url": base_url,
        }

    t0 = time.perf_counter()
    status, data, err = _http_json(
        f"{base_url}/models",
        method="GET",
        api_key=api_key,
        timeout=timeout,
    )
    if status == 200 and data is not None:
        latency_ms = int(round((time.perf_counter() - t0) * 1000))
        return {
            "ok": True,
            "models": _extract_models(data),
            "latency_ms": latency_ms,
            "error": "",
            "base_url": base_url,
        }

    if status in (404, 405, 501):
        probe_model = model or "gpt-4o-mini"
        p_status, p_data, p_err = _http_json(
            f"{base_url}/chat/completions",
            method="POST",
            payload={
                "model": probe_model,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 4,
                "temperature": 0.0,
            },
            api_key=api_key,
            timeout=timeout,
        )
        latency_ms = int(round((time.perf_counter() - t0) * 1000))
        if p_status == 200 and isinstance(p_data, dict):
            used_model = str(p_data.get("model") or probe_model).strip()
            return {
                "ok": True,
                "models": [used_model] if used_model else [],
                "latency_ms": latency_ms,
                "error": "",
                "base_url": base_url,
            }
        return {
            "ok": False,
            "models": [],
            "latency_ms": latency_ms,
            "error": p_err or err or "接口探测失败",
            "base_url": base_url,
        }

    latency_ms = int(round((time.perf_counter() - t0) * 1000))
    return {
        "ok": False,
        "models": [],
        "latency_ms": latency_ms,
        "error": err or f"连接失败 (HTTP {status})",
        "base_url": base_url,
    }


def _dedup_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _clean_url_token(url: str) -> str:
    return url.rstrip(".,;:!?)）]】\"'")


def _check_fact_preservation(orig: str, rewritten: str) -> list[str]:
    """核对改写后是否丢失了原文中的数字/百分比/年份、引用标记或 URL。"""
    warnings: list[str] = []
    orig_s = orig or ""
    new_s = rewritten or ""

    # 1. URL 核对
    orig_urls = _dedup_preserve_order([_clean_url_token(u) for u in _URL_RE.findall(orig_s)])
    missing_urls = [u for u in orig_urls if u and u not in new_s]
    if missing_urls:
        sample = "、".join(missing_urls[:5])
        suffix = f" 等共 {len(missing_urls)} 个" if len(missing_urls) > 5 else ""
        warnings.append(f"疑似遗漏链接：{sample}{suffix}")

    orig_no_url = _URL_RE.sub(" ", orig_s)
    new_no_url = _URL_RE.sub(" ", new_s)

    # 2. 引用标记核对（[1]、(2024)、（2024））
    orig_brackets = _dedup_preserve_order(_CITE_BRACKET_RE.findall(orig_no_url))
    missing_cites = [c for c in orig_brackets if c not in new_no_url]

    orig_years = _dedup_preserve_order(_CITE_YEAR_RE.findall(orig_no_url))
    for cy in orig_years:
        year_digits = cy[1:-1]
        if (
            cy not in new_no_url
            and f"({year_digits})" not in new_no_url
            and f"（{year_digits}）" not in new_no_url
        ):
            missing_cites.append(cy)

    missing_cites = _dedup_preserve_order(missing_cites)
    if missing_cites:
        sample = "、".join(missing_cites[:8])
        suffix = f" 等共 {len(missing_cites)} 处" if len(missing_cites) > 8 else ""
        warnings.append(f"疑似遗漏引用标记：{sample}{suffix}")

    # 3. 数字 / 百分比 / 年份核对（先去掉已核对的引用方括号避免重复报纯序号）
    orig_for_num = _CITE_YEAR_RE.sub(" ", _CITE_BRACKET_RE.sub(" ", orig_no_url))
    new_for_num = _CITE_BRACKET_RE.sub(" ", new_no_url)
    # 兼容千分位逗号（如 1,200 <-> 1200）
    orig_for_num_norm = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", orig_for_num)
    new_for_num_norm = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", new_for_num)

    orig_nums = _dedup_preserve_order(_NUMBER_RE.findall(orig_for_num_norm))
    new_num_set = set(_NUMBER_RE.findall(new_for_num_norm))
    missing_nums = [n for n in orig_nums if n not in new_num_set]
    if missing_nums:
        sample = "、".join(missing_nums[:10])
        suffix = f" 等共 {len(missing_nums)} 处" if len(missing_nums) > 10 else ""
        warnings.append(f"疑似遗漏数字/比例/年份：{sample}{suffix}")

    return warnings


def _is_table_block(lines: list[str]) -> bool:
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty:
        return False
    return all(_TABLE_LINE_RE.match(ln) for ln in non_empty)


def _split_segments(text: str) -> list[tuple[str, str]]:
    """将文本拆分为 (kind, content) 序列，严格保护围栏代码块、标题、表格与空白分隔。

    kind 取值：
      - "pass": 原样保留（空白、围栏代码块、Markdown 标题、表格、分割线）
      - "text": 需要送入大模型改写的正文段
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    n = len(lines)
    raw_blocks: list[tuple[str, str]] = []
    i = 0

    while i < n:
        ln = lines[i]

        # 1. 围栏代码块（支持内部含空行）
        m_fence = _FENCE_RE.match(ln)
        if m_fence:
            fence_char = m_fence.group(1)[0]
            fence_len = len(m_fence.group(1))
            close_re = re.compile(rf"^\s*{re.escape(fence_char)}{{{fence_len},}}\s*$")
            buf = [ln]
            i += 1
            while i < n:
                buf.append(lines[i])
                if close_re.match(lines[i]):
                    i += 1
                    break
                i += 1
            raw_blocks.append(("pass", "\n".join(buf)))
            continue

        # 2. 空行块（完整保留连续空行）
        if not ln.strip():
            buf = [ln]
            i += 1
            while i < n and not lines[i].strip():
                buf.append(lines[i])
                i += 1
            raw_blocks.append(("sep", "\n".join(buf)))
            continue

        # 3. Markdown 标题行 / 分割线
        if _HEADING_RE.match(ln) or _HR_RE.match(ln):
            raw_blocks.append(("pass", ln))
            i += 1
            continue

        # 4. Markdown 表格块
        if _TABLE_LINE_RE.match(ln):
            buf = [ln]
            i += 1
            while i < n and _TABLE_LINE_RE.match(lines[i]):
                buf.append(lines[i])
                i += 1
            raw_blocks.append(("pass", "\n".join(buf)))
            continue

        # 5. 普通正文段（直到空行或特殊 Markdown 结构）
        buf = [ln]
        i += 1
        while i < n:
            nxt = lines[i]
            if (
                not nxt.strip()
                or _FENCE_RE.match(nxt)
                or _HEADING_RE.match(nxt)
                or _HR_RE.match(nxt)
                or _TABLE_LINE_RE.match(nxt)
            ):
                break
            buf.append(nxt)
            i += 1
        if _is_table_block(buf):
            raw_blocks.append(("pass", "\n".join(buf)))
        else:
            raw_blocks.append(("text", "\n".join(buf)))

    return raw_blocks


def _split_long_paragraph(par: str, max_chars: int = MAX_CHUNK_CHARS) -> list[str]:
    """对超过长度上限的单段正文按句末标点切分，避免超出模型上下文。"""
    if len(par) <= max_chars:
        return [par]
    pieces = [p for p in _SENT_BREAK_RE.split(par) if p]
    if len(pieces) <= 1:
        # 找不到句末标点时按固定长度温和切分
        return [par[k : k + max_chars] for k in range(0, len(par), max_chars)]
    chunks: list[str] = []
    cur = ""
    for piece in pieces:
        if cur and len(cur) + len(piece) > max_chars:
            chunks.append(cur)
            cur = piece
        else:
            cur += piece
    if cur:
        chunks.append(cur)
    return chunks


def _pack_chunks(
    blocks: list[tuple[str, str]], max_chars: int = MAX_CHUNK_CHARS
) -> list[tuple[str, str, str]]:
    """将相邻正文段合并为 <= max_chars 的改写块，同时保留原文分隔符。

    返回 list of (kind, content, join_sep)：
      - kind == "pass": content 原样输出
      - kind == "chunk": content 送入 LLM 改写
      - kind == "chunk_split": 单段过长拆分后的子块（join_sep 为 ""）
    """
    packed: list[tuple[str, str, str]] = []
    n = len(blocks)
    i = 0

    while i < n:
        kind, content = blocks[i]
        if kind != "text":
            packed.append(("pass", content, "\n"))
            i += 1
            continue

        # 收集连续的 text + sep + text 组，合并到 max_chars 上限
        if len(content) > max_chars:
            for sub in _split_long_paragraph(content, max_chars):
                packed.append(("chunk_split", sub, ""))
            i += 1
            continue

        cur_text = content
        j = i + 1
        while j < n:
            if blocks[j][0] == "sep" and j + 1 < n and blocks[j + 1][0] == "text":
                sep_str = "\n" + blocks[j][1] + "\n"
                nxt_text = blocks[j + 1][1]
                if len(cur_text) + len(sep_str) + len(nxt_text) <= max_chars:
                    cur_text = cur_text + sep_str + nxt_text
                    j += 2
                    continue
            break

        packed.append(("chunk", cur_text, "\n"))
        i = j

    return packed


def _build_system_prompt(style: str, strength: int) -> str:
    style_desc = _STYLE_PROMPTS.get(style) or _STYLE_PROMPTS["plain"]
    level = max(1, min(3, int(strength)))
    strength_desc = _STRENGTH_PROMPTS[level]
    return (
        "你是一名资深中文文字编辑，负责把带有明显 AI 生成腔调的文本改写得更像真人自然写作。\n"
        f"{style_desc}\n"
        f"{strength_desc}\n"
        "硬性要求：\n"
        "1. 严格保留原文中的全部事实、数据、数字、百分比、年份、专有名词、引用标记（如 [1]、(2024)）和 URL，严禁增删或篡改。\n"
        "2. 保留原有的段落分段结构（空行分隔）。\n"
        "3. 避免使用「值得注意的是」「总而言之」「综上所述」「不仅如此」「与此同时」「赋能」「抓手」「闭环」等常见 AI 套话。\n"
        "4. 只输出改写后的正文文本本身，不要添加任何开场白、解释、注释、外层引号或 Markdown 代码块包裹。"
    )


def _clean_llm_output(raw: str, orig_chunk: str) -> str:
    """清理模型偶尔输出的多余开场白、外层围栏代码块、引用前缀与尾注。"""
    s = (raw or "").strip()
    if not s:
        return orig_chunk

    # 剥离外层误加的 ```...``` 围栏
    if not orig_chunk.lstrip().startswith(("```", "~~~")):
        m = re.match(r"^```[a-zA-Z0-9_-]*\s*\n([\s\S]*?)\n```\s*$", s)
        if m:
            s = m.group(1).strip()

    # 剥离常见开场白（如 "以下是改写后的内容：\n"）
    s = _PREAMBLE_RE.sub("", s, count=1).strip()

    # 剥离外层误加的 Markdown 引用符号（仅当全部非空行都被 > 包裹且原文不是引用）
    if not orig_chunk.lstrip().startswith(">"):
        lines = s.split("\n")
        non_empty = [ln for ln in lines if ln.strip()]
        if non_empty and all(ln.lstrip().startswith(">") for ln in non_empty):
            s = "\n".join(re.sub(r"^\s*>\s?", "", ln) for ln in lines).strip()

    # 剥离整段误包的外层成对引号
    for lq, rq in (('"', '"'), ("“", "”"), ("「", "」")):
        if (
            len(s) >= 2
            and s.startswith(lq)
            and s.endswith(rq)
            and not orig_chunk.strip().startswith(lq)
            and (
                (lq == rq and s.count(lq) == 2)
                or (lq != rq and s.count(lq) == 1 and s.count(rq) == 1)
            )
        ):
            s = s[1:-1].strip()
            break

    # 剥离末尾模型自作主张加的“（注：...）”
    if not _TRAILER_NOTE_RE.search(orig_chunk):
        s = _TRAILER_NOTE_RE.sub("", s).strip()

    return s if s else (raw or "").strip()


def _call_chat_completion(
    chunk: str,
    *,
    base_url: str,
    model: str,
    api_key: str,
    system_prompt: str,
    temperature: float,
    timeout: int,
) -> str:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": chunk},
        ],
        "temperature": temperature,
    }
    status, data, err = _http_json(
        f"{base_url}/chat/completions",
        method="POST",
        payload=payload,
        api_key=api_key,
        timeout=timeout,
    )
    if status != 200 or not isinstance(data, dict):
        raise RuntimeError(err or f"模型接口调用失败 (HTTP {status})")

    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("模型接口返回缺少 choices 字段")

    first = choices[0] if isinstance(choices[0], dict) else {}
    msg = first.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("content"), str):
        content = msg["content"]
    elif isinstance(first.get("text"), str):
        content = first["text"]
    else:
        raise RuntimeError("模型接口返回内容为空")

    return _clean_llm_output(content, chunk)


def rewrite_text(
    text: str,
    *,
    style: str = "academic",
    strength: int = 2,
    cfg: dict[str, Any] | None = None,
    run_rules_first: bool = True,
    seed: int = 42,
) -> dict[str, Any]:
    """使用 OpenAI 兼容大模型对文本进行深度降痕改写。

    自动先做规则预处理（可选）、跳过 Markdown 结构块、分块调用模型、
    评测前后 AI 痕迹分，并检查事实数字/引用/链接是否遗漏。
    """
    src_text = (text or "").lstrip("\ufeff")
    before = score.analyze(src_text)

    effective = _merge_config(get_llm_config(), cfg)
    base_url = _normalize_base_url(effective.get("base_url", ""))
    model = str(effective.get("model") or "").strip()
    api_key = str(effective.get("api_key") or "").strip()
    temperature = _clamp_float(effective.get("temperature"), 0.0, 2.0, DEFAULT_TEMPERATURE)
    timeout = _clamp_int(effective.get("timeout"), 5, 600, DEFAULT_TIMEOUT)

    if run_rules_first:
        rule_strength = min(max(int(strength), 0), 2)
        r0 = textops.humanize(
            src_text,
            style=style,
            strength=rule_strength,
            seed=seed,
            human_touch=False,
        )
        work_text = r0["text"]
        rule_hits = int(r0["hits"])
        zw_removed = int(r0["zw_removed"])
    else:
        work_text, zw_removed = textops.strip_invisible_watermarks(src_text)
        rule_hits = 0

    blocks = _split_segments(work_text)
    packed = _pack_chunks(blocks, max_chars=MAX_CHUNK_CHARS)
    need_llm = any(kind in ("chunk", "chunk_split") for kind, _, _ in packed)

    if need_llm:
        if not base_url:
            raise ValueError("请先配置大模型接口地址 (Base URL)")
        if not base_url.lower().startswith(("http://", "https://")):
            raise ValueError("接口地址必须以 http:// 或 https:// 开头")
        if not model:
            raise ValueError("请先配置模型名称 (Model)")

    system_prompt = _build_system_prompt(style, strength)
    out_parts: list[tuple[str, str]] = []
    chunk_count = 0

    for kind, content, _join_sep in packed:
        if kind == "pass":
            out_parts.append(("pass", content))
        else:
            chunk_count += 1
            rewritten = _call_chat_completion(
                content,
                base_url=base_url,
                model=model,
                api_key=api_key,
                system_prompt=system_prompt,
                temperature=temperature,
                timeout=timeout,
            )
            out_parts.append((kind, rewritten))

    # 重组输出，保证拆分出的同一段落无缝拼接，其余块用换行连接
    rebuilt: list[str] = []
    for idx, (kind, content) in enumerate(out_parts):
        if idx > 0:
            prev_kind = out_parts[idx - 1][0]
            if not (prev_kind == "chunk_split" and kind == "chunk_split"):
                rebuilt.append("\n")
        rebuilt.append(content)

    out_text = "".join(rebuilt)
    out_text = re.sub(r"[ \t]+\n", "\n", out_text)
    out_text = re.sub(r"\n{3,}", "\n\n", out_text).strip()

    after = score.analyze(out_text)
    warnings = _check_fact_preservation(src_text, out_text)

    return {
        "text": out_text,
        "before": before,
        "after": after,
        "rule_hits": rule_hits,
        "zw_removed": zw_removed,
        "chunks": chunk_count,
        "model": model,
        "warnings": warnings,
    }
