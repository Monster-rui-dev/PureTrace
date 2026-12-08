"""
文本人性化引擎。

管线（顺序固定，可复现）：
  保护代码块/URL  →  按文体分级的词语层替换  →  标点清理
  →  句长手术（长句拆、短句合，拉宽 burstiness）  →  段落手术（保留原空行）
  →  可选短句注入  →  还原
"""
from __future__ import annotations

import random
import re

from .lexicon import HUMAN_FILLERS, PUNCT_FIXES, REPLACE_RULES, STYLE_OVERRIDES


def read_text_file(path: str) -> str:
    """稳健读取文本/源码文件：优先识别 UTF-16/UTF-8 BOM，失败自动回退 GB18030。"""
    with open(path, "rb") as f:
        raw = f.read()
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


INVISIBLE_WATERMARK_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad]")
ODD_SPACE_RE = re.compile(r"[\u00a0\u202f\u2000-\u200a]")


def strip_invisible_watermarks(text: str) -> tuple[str, int]:
    """清理不可见零宽水印字符并归一化非标准空白，返回 (干净文本, 清理数量)。"""
    cleaned, n1 = INVISIBLE_WATERMARK_RE.subn("", text)
    cleaned, n2 = ODD_SPACE_RE.subn(" ", cleaned)
    return cleaned, n1 + n2


_SENT_SPLIT = re.compile(r"([。！？；!?]|…{2,}|\.{3,})")
_CJK = re.compile(r"[\u4e00-\u9fff]")
_TOKEN_PROTECT = re.compile(
    r"```.*?```|`[^`\n]+`|https?://\S+|\[[^\]]*\]\([^)]*\)|@[\w.\-]+",
    re.S,
)
_MARKER = "\x00PH{}\x00"


def cjk_len(s: str) -> int:
    """中文计字：汉字 1 个，其它（英文词、数字串）按词计。"""
    n = len(_CJK.findall(s))
    n += len(re.findall(r"[A-Za-z]+|\d+(?:\.\d+)?", s))
    n += len(re.findall(r"[\u3000-\u303f\uff00-\uffef]", s)) // 3
    return n


def protect(text: str):
    store = []

    def _stash(m):
        store.append(m.group(0))
        return _MARKER.format(len(store) - 1)

    return _TOKEN_PROTECT.sub(_stash, text), store


def restore(text: str, store) -> str:
    for i, frag in enumerate(store):
        text = text.replace(_MARKER.format(i), frag)
    return text


def _shift_backrefs(cand: str, offset: int) -> str:
    return re.sub(r"\\(\d+)", lambda m: r"\g<%d>" % (int(m.group(1)) + offset), cand)


def _build_matcher(include_extra: bool = True, style: str = "plain"):
    """合并规则为单遍大正则。优先级：用户规则(2) > 文体覆盖(1) > 内置通用(0)，同级按长度降序。"""
    pool = [(p, c, pr, 0) for p, c, pr in REPLACE_RULES]
    style_cfg = STYLE_OVERRIDES.get(style) or {}
    for p, c, pr in style_cfg.get("rules", []):
        pool.append((p, c, pr, 1))
    if include_extra:
        pool += [(p, c, pr, 2) for p, c, pr in _EXTRA_RULES]

    rules = sorted(pool, key=lambda r: (-r[3], -len(r[0])))
    parts, meta, offset = [], [], 0
    for slot, (pat, cands, prob, src) in enumerate(rules):
        groups = re.compile(pat).groups
        name = "R%d" % slot
        parts.append(f"(?P<{name!s}>{pat!s})")
        meta.append({
            "name": name,
            "cands": [_shift_backrefs(c, offset + 1) for c in cands],
            "prob": prob,
            "ngroups": groups,
            "src": src,
        })
        offset += groups + 1
    matcher = re.compile("|".join(parts))
    return matcher, {m["name"]: m for m in meta}


_EXTRA_RULES: list = []
_RULES_SOURCE: str = "内置"
_CACHE: dict = {}


def _get_matcher(style: str, include_extra: bool):
    key = (style, include_extra)
    if key not in _CACHE:
        _CACHE[key] = _build_matcher(include_extra=include_extra, style=style)
    return _CACHE[key]


def reload_rules(extra_rules=None, source: str = "内置") -> int:
    global _EXTRA_RULES, _RULES_SOURCE, _CACHE
    _EXTRA_RULES = list(extra_rules or [])
    _RULES_SOURCE = source
    _CACHE = {}
    return len(_EXTRA_RULES)


def rules_info() -> str:
    return "%s（内置 %d 条 + 自定义 %d 条）" % (
        _RULES_SOURCE, len(REPLACE_RULES), len(_EXTRA_RULES)
    )


_STASH_OPEN, _STASH_CLOSE = "\x01", "\x02"


def _apply_once(
    text: str,
    rng: random.Random,
    strength: int = 2,
    style: str = "plain",
    matcher=None,
    table=None,
    stash=None,
):
    hits = [0]
    if matcher is None or table is None:
        matcher, table = _get_matcher(style, True)
    style_scale = (STYLE_OVERRIDES.get(style) or {}).get("prob_scale", 1.0)

    def _repl(m):
        rule = table[m.lastgroup]
        if rule.get("src") == 2:
            p = rule["prob"]
        else:
            p = rule["prob"] * style_scale
            if strength >= 3:
                p = min(1.0, p * 1.15)
            elif strength <= 0:
                p *= 0.5
        if rng.random() > p:
            return m.group(0)
        cand = rng.choice(rule["cands"])
        try:
            out = m.expand(cand)
        except re.error:
            out = cand
        if out == m.group(0):
            return out
        hits[0] += 1
        if stash is not None and rule.get("src") == 2 and out:
            stash.append(out)
            return "%s%d%s" % (_STASH_OPEN, len(stash) - 1, _STASH_CLOSE)
        return out

    return matcher.sub(_repl, text), hits[0]


def _unstash(text: str, stash: list) -> str:
    for i, frag in enumerate(stash):
        text = text.replace("%s%d%s" % (_STASH_OPEN, i, _STASH_CLOSE), frag)
    return text


def apply_rules(
    text: str,
    rng: random.Random,
    strength: int = 2,
    style: str = "academic",
    rounds: int = 2,
) -> tuple[str, int]:
    stash = []
    m_all, t_all = _get_matcher(style, True)
    m_bi, t_bi = _get_matcher(style, False)
    text, total = _apply_once(text, rng, strength, style, m_all, t_all, stash)
    for _ in range(max(1, rounds) - 1):
        if total == 0:
            break
        text, h = _apply_once(text, rng, strength, style, m_bi, t_bi)
        total += h
        if h == 0:
            break
    return _unstash(text, stash), total


def fix_punct(text: str) -> str:
    for pat, rep in PUNCT_FIXES:
        text = re.sub(pat, rep, text, flags=re.M)
    return text


def split_sentences(par: str):
    out, buf = [], ""
    for piece in _SENT_SPLIT.split(par):
        if not piece:
            continue
        if _SENT_SPLIT.fullmatch(piece):
            out.append((buf, piece))
            buf = ""
        else:
            buf += piece
    if buf.strip():
        out.append((buf, ""))
    return out


_HEAD_BAD_TAIL = "的了着过和与或而这那是就有在从对把被为以用来做使让给"
_HEAD_BAD_WORDS = (
    "来看", "而言", "说来", "方面", "同时", "此外", "另外", "然而", "因此", "但是",
    "所以", "其中", "对此", "就此", "为例", "的话", "的时候", "之后", "之前", "以来",
)
_TAIL_BAD_HEAD = "还也就又更而且但即都尤曾反结同另不再才其此该很太"
_TAIL_BAD_WORDS = (
    "反过来", "换句话说", "同时", "另外", "不过", "结果", "所以", "因此", "但是", "然后",
    "于是", "尤其", "而且", "并且", "反之", "也就是说", "换言之", "以及", "从而", "进而",
    "何况", "尚且", "甚至", "总之", "综上", "使得", "以便", "用以", "需要", "可以",
    "能够", "应当", "应该", "必须", "还要", "也要", "才有", "才能", "才可",
)


def _ok_cut(sent: str, pos: int, min_len: int = 8) -> bool:
    head = sent[:pos].strip()
    tail = sent[pos + 1:].lstrip("，,；;：: ")
    if not head or not tail:
        return False
    if head[-1] in _HEAD_BAD_TAIL:
        return False
    if any(head.endswith(w) for w in _HEAD_BAD_WORDS):
        return False
    if tail[0] in _TAIL_BAD_HEAD:
        return False
    if any(tail.startswith(w) for w in _TAIL_BAD_WORDS):
        return False
    if cjk_len(head) < min_len or cjk_len(tail) < min_len:
        return False
    return True


def _cut_point(sent: str, lo: int, hi: int, target: float, relaxed: bool = False):
    cands = [m.start() for m in re.finditer(r"[，,；;：:]", sent) if lo <= m.start() <= hi]
    if not cands:
        return None
    cands.sort(key=lambda i: abs(i - target * len(sent)))
    min_len = 6 if relaxed else 8
    for i in cands:
        if _ok_cut(sent, i, min_len):
            return i
    return None


_LEAD_ONLY = (
    "先说", "先看", "首先", "其次", "再次", "最后", "第一", "第二", "第三", "总之",
    "综上", "总的看", "总的来看", "大体上", "整体上", "说到底", "合起来说", "合起来看",
    "要看到", "要说明的是", "有一点", "有个细节",
)


def _cv(vals) -> float:
    m = sum(vals) / len(vals)
    if not m:
        return 0.0
    var = sum((x - m) ** 2 for x in vals) / len(vals)
    return (var ** 0.5) / m


def _split_at(sents, i, min_len=8):
    body, end = sents[i]
    if cjk_len(body) < 22:
        return None
    char_len = len(body)
    pos = _cut_point(
        body,
        max(7, int(char_len * 0.16)),
        int(char_len * 0.84),
        0.5,
        relaxed=(min_len < 8),
    )
    if pos is None:
        return None
    head = body[:pos].strip()
    tail = body[pos + 1:].lstrip("，,；;：: ").strip()
    if cjk_len(head) < min_len or cjk_len(tail) < min_len:
        return None
    out = list(sents)
    out[i] = (head, "。")
    out.insert(i + 1, (tail, end if end else "。"))
    return out


def _merge_at(sents, i, cap=64):
    a, ea = sents[i]
    b, eb = sents[i + 1]
    la, lb = cjk_len(a), cjk_len(b)
    if ea not in ("。", "！", "？", "；", "…"):
        return None
    if la + lb > cap or la < 8 or lb < 8:
        return None
    if la > 46 or lb > 46:
        return None
    if any(b.startswith(w) for w in _LEAD_ONLY):
        return None
    out = list(sents)
    out[i] = (a + "，" + b, eb)
    del out[i + 1]
    return out


def surgical(
    par: str,
    rng: random.Random,
    strength: int = 2,
    style: str = "academic",
    target_cv: float | None = None,
):
    sents = split_sentences(par)
    if len(sents) < 2 or strength <= 0:
        return par

    base_cv = {1: 0.46, 2: 0.6, 3: 0.72}.get(strength, 0.6)
    cv_delta = (STYLE_OVERRIDES.get(style) or {}).get("target_cv_delta", 0.0)
    goal_cv = target_cv if target_cv is not None else max(0.35, min(0.85, base_cv + cv_delta))
    merge_cap = {1: 58, 2: 66, 3: 76}.get(strength, 66)
    budget = max(2, int(len(sents) * 0.9 * strength) + 1)

    cur = _cv([cjk_len(b) for b, _ in sents])
    ops = 0

    while cur < goal_cv and ops < budget:
        best_gain, best_state = 0.004, None

        for i in range(len(sents)):
            cand = _split_at(sents, i)
            if cand:
                g = _cv([cjk_len(b) for b, _ in cand]) - cur
                if g > best_gain:
                    best_gain, best_state = g, cand

        for i in range(len(sents) - 1):
            cand = _merge_at(sents, i, cap=merge_cap)
            if cand:
                g = _cv([cjk_len(b) for b, _ in cand]) - cur
                if g > best_gain:
                    best_gain, best_state = g, cand

        if best_state is None:
            break
        sents = best_state
        cur = _cv([cjk_len(b) for b, _ in sents])
        ops += 1

    guard = 0
    while cur < goal_cv * 0.85 and strength >= 2 and guard < 3:
        guard += 1
        improved = False
        for i in sorted(range(len(sents)), key=lambda k: -cjk_len(sents[k][0])):
            cand = _split_at(sents, i, min_len=6)
            if cand and _cv([cjk_len(b) for b, _ in cand]) > cur + 0.004:
                sents, cur, improved = cand, _cv([cjk_len(b) for b, _ in cand]), True
                break
        if not improved:
            break

    return "".join(b + e for b, e in sents)


def paragraph_surgery(text: str, rng: random.Random, strength: int = 2) -> str:
    """段落长度手术：只切分最长的正文段，同时严格保留原文的空行排版。"""
    if strength <= 0:
        return text
    lines = text.split("\n")
    nonempty_idx = [
        i
        for i, ln in enumerate(lines)
        if ln.strip() and not ln.strip().startswith(("#", "|", ">", "- ", "* ", "\x00PH"))
    ]
    if len(nonempty_idx) < 3:
        return text
    lens = [cjk_len(lines[i]) for i in nonempty_idx]
    mean = sum(lens) / len(lens)
    if not mean:
        return text
    cv = (sum((x - mean) ** 2 for x in lens) / len(lens)) ** 0.5 / mean
    if cv >= 0.28:
        return text

    best_pos = max(range(len(nonempty_idx)), key=lambda k: lens[k])
    line_idx = nonempty_idx[best_pos]
    target = lines[line_idx]
    lead = target[: len(target) - len(target.lstrip())]
    sents = split_sentences(target.strip())
    if len(sents) < 4:
        return text
    cut = max(2, min(len(sents) // 2, len(sents) - 2))
    left = "".join(b + e for b, e in sents[:cut]).strip()
    right = "".join(b + e for b, e in sents[cut:]).strip()
    if not left or not right:
        return text
    sep = "\n\n" if "\n\n" in text else "\n"
    lines[line_idx] = lead + left + sep + lead + right
    return "\n".join(lines)


def inject_burst(text: str, rng: random.Random, style: str, rate: float = 0.35) -> str:
    """按概率插入极短句，制造人类特有的呼吸感。默认关闭，--human-touch 打开。"""
    pool = HUMAN_FILLERS.get(style) or HUMAN_FILLERS["plain"]
    prob = max(0.0, min(1.0, rate))
    pars = text.split("\n")
    out = []
    for p in pars:
        if cjk_len(p) < 60 or rng.random() > prob:
            out.append(p)
            continue
        sents = split_sentences(p)
        if len(sents) < 3:
            out.append(p)
            continue
        idx = rng.randrange(1, len(sents))
        fill = rng.choice(pool)
        rebuilt = []
        for k, (b, e) in enumerate(sents):
            if k == idx:
                b = b + e + fill
                e = ""
            rebuilt.append((b, e))
        out.append("".join(b + e for b, e in rebuilt))
    return "\n".join(out)


def humanize(
    text: str,
    style: str = "academic",
    strength: int = 2,
    seed: int = 42,
    human_touch: bool = False,
) -> dict:
    """返回 dict：text / hits / zw_removed。"""
    text = text.lstrip("\ufeff")
    rng = random.Random(seed)
    protected, store = protect(text)

    protected, zw_removed = strip_invisible_watermarks(protected)

    out, hits = apply_rules(protected, rng, strength, style=style)
    hits += zw_removed
    out = fix_punct(out)

    pars = out.split("\n")
    processed = []
    for p in pars:
        stripped = p.strip()
        if not stripped:
            processed.append(p)
            continue
        if (
            stripped.startswith(("#", "|", ">", "- ", "* "))
            or re.match(r"^\d+[.、]", stripped)
            or stripped.startswith("\x00PH")
        ):
            processed.append(p)
            continue
        lead = p[: len(p) - len(p.lstrip())]
        processed.append(lead + surgical(stripped, rng, strength, style))

    out = "\n".join(processed)
    out = paragraph_surgery(out, rng, strength)

    if human_touch:
        out = inject_burst(out, rng, style, rate=0.45)

    out = restore(out, store)
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()

    return {"text": out, "hits": hits, "zw_removed": zw_removed}
