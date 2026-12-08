"""
AI 痕迹打分器（检测侧）。

每项归一到 0~1，加权得到 0~100 的 AI 痕迹分。经验刻度：
  < 25 低   |  25-45 偏低  |  45-65 中等  |  65-82 高  |  > 82 很高
"""
from __future__ import annotations

import re
import statistics as st

from .lexicon import AI_PHRASES, AI_PHRASES_EN, CLOSERS, CONNECTIVES, CONNECTIVES_EN
from .textops import INVISIBLE_WATERMARK_RE, ODD_SPACE_RE, cjk_len, split_sentences

_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_EN_WORD = re.compile(r"[A-Za-z]+")
_EMDASH = re.compile(r"——|—")
_PARALLEL = [
    r"不仅[^。]{2,40}而且",
    r"既[^。]{2,30}又",
    r"一方面[^。]{2,40}另一方面",
    r"首先[^。]{2,60}其次",
    r"不是[^。]{2,30}而是",
    r"越[^。]{2,20}越",
    r"无论[^。]{2,40}都",
    r"只有[^。]{2,40}才",
]


def _norm(x: float, lo: float, hi: float) -> float:
    if hi == lo:
        return 0.5
    return max(0.0, min(1.0, (x - lo) / (hi - lo)))


def _sentences(text: str):
    out = []
    for par in text.split("\n"):
        par = par.strip()
        if not par or par.startswith(("#", "|", "```")):
            continue
        for body, _ in split_sentences(par):
            body = body.strip()
            if cjk_len(body) >= 2:
                out.append(body)
    return out


def _ttr_windows(text: str, win: int = 120) -> float:
    """滑动窗口的词汇/字符 type-token ratio 均值；纯英文自动切到词级 TTR。"""
    chars = [c for s in _CJK_RUN.findall(text) for c in s]
    if chars:
        if len(chars) < win:
            return len(set(chars)) / len(chars)
        vals = []
        for i in range(0, len(chars) - win + 1, max(1, win // 2)):
            seg = chars[i : i + win]
            vals.append(len(set(seg)) / len(seg))
        return sum(vals) / len(vals) if vals else 0.5

    words = [w.lower() for w in _EN_WORD.findall(text)]
    if not words:
        return 0.5
    ewin = 80
    if len(words) < ewin:
        return len(set(words)) / len(words)
    vals = []
    for i in range(0, len(words) - ewin + 1, max(1, ewin // 2)):
        seg = words[i : i + ewin]
        vals.append(len(set(seg)) / len(seg))
    return sum(vals) / len(vals) if vals else 0.5


def analyze(text: str) -> dict:
    text = text.lstrip("\ufeff")
    sents = _sentences(text)
    n_char = max(1, cjk_len(text))
    lens = [cjk_len(s) for s in sents] or [0]

    mean_len = sum(lens) / len(lens)
    sd = st.pstdev(lens) if len(lens) > 1 else 0.0
    cv = sd / mean_len if mean_len else 0.0
    mid_share = sum(1 for L in lens if 25 <= L <= 45) / len(lens)

    low = text.lower()

    def count_phrases(table):
        c = 0
        for ph in table:
            c += low.count(ph.lower())
        return c

    phrase_hits = count_phrases(AI_PHRASES) + count_phrases(AI_PHRASES_EN)
    conn_hits = count_phrases(CONNECTIVES) + count_phrases(CONNECTIVES_EN)
    closer_hits = count_phrases(CLOSERS)
    invisible_chars = len(INVISIBLE_WATERMARK_RE.findall(text)) + len(ODD_SPACE_RE.findall(text))
    phrase_density = phrase_hits / n_char * 1000
    conn_density = conn_hits / n_char * 1000
    closer_density = closer_hits / n_char * 1000

    cjk_count = sum(len(s) for s in _CJK_RUN.findall(text))
    en_count = len(_EN_WORD.findall(text))
    is_en_dominant = en_count > cjk_count * 2
    p_hi = 65.0 if is_en_dominant else 16.0
    c_hi = 60.0 if is_en_dominant else 24.0

    ttr = _ttr_windows(text)

    pars = [p.strip() for p in text.split("\n") if p.strip() and not p.strip().startswith(("#", "|"))]
    plens = [cjk_len(p) for p in pars] or [0]
    p_mean = sum(plens) / len(plens)
    p_cv = st.pstdev(plens) / p_mean if len(plens) > 1 and p_mean else 0.0

    comma_chain = 0
    for s in sents:
        if len(re.findall(r"[，,]", s)) >= 4:
            comma_chain += 1
    chain_share = comma_chain / len(sents) if sents else 0

    dash_density = len(_EMDASH.findall(text)) / n_char * 1000

    parallel = sum(len(re.findall(p, text)) for p in _PARALLEL)
    parallel_density = parallel / n_char * 1000

    s1 = _norm(mid_share, 0.25, 0.85) * (1 - _norm(cv, 0.35, 0.95)) * 0.6 + _norm(mid_share, 0.25, 0.85) * 0.4
    s2 = _norm(phrase_density, 1.5, p_hi)
    s3 = _norm(conn_density, 3.0, c_hi)
    s4 = 1 - _norm(ttr, 0.42, 0.8)
    s5 = 1 - _norm(p_cv, 0.12, 0.75)
    s6 = _norm(chain_share, 0.05, 0.55)
    s7 = _norm(dash_density, 0.3, 9.0)
    s8 = _norm(parallel_density, 0.2, 6.0)

    weights = {
        "s1": 0.16, "s2": 0.24, "s3": 0.14, "s4": 0.12,
        "s5": 0.08, "s6": 0.1, "s7": 0.08, "s8": 0.08,
    }
    parts = {
        "s1": s1, "s2": s2, "s3": s3, "s4": s4,
        "s5": s5, "s6": s6, "s7": s7, "s8": s8,
    }
    score = sum(parts[k] * w for k, w in weights.items()) * 100
    score = min(100.0, score + _norm(closer_density, 0.2, 4.0) * 6 + min(12.0, invisible_chars * 2.5))

    if score < 25:
        band = "低（接近人类手写）"
    elif score < 45:
        band = "偏低"
    elif score < 65:
        band = "中等"
    elif score < 82:
        band = "高（像 AI 直出）"
    else:
        band = "很高（AI 直出特征明显）"

    return {
        "score": round(score, 1),
        "band": band,
        "chars": n_char,
        "sentences": len(sents),
        "mean_sent_len": round(mean_len, 1),
        "sent_len_sd": round(sd, 1),
        "burstiness_cv": round(cv, 3),
        "mid_len_share": round(mid_share, 3),
        "phrase_density": round(phrase_density, 2),
        "connective_density": round(conn_density, 2),
        "ttr": round(ttr, 3),
        "para_cv": round(p_cv, 3),
        "comma_chain_share": round(chain_share, 3),
        "emdash_density": round(dash_density, 2),
        "parallel_density": round(parallel_density, 2),
        "invisible_chars": invisible_chars,
        "components": {k: round(v, 3) for k, v in parts.items()},
    }


def report(before: dict, after: dict | None = None) -> str:
    lines = []
    a = before
    lines.append("AI 痕迹评测")
    lines.append("==============================================")
    lines.append(f"  字数            {a['chars']}")
    lines.append(f"  句数            {a['sentences']}")
    lines.append(f"  平均句长        {a['mean_sent_len']} 字")
    lines.append(f"  句长标准差      {a['sent_len_sd']}")
    lines.append(f"  burstiness(CV)  {a['burstiness_cv']}   ← 越高越像人")
    lines.append(f"  中等句占比      {a['mid_len_share']}   ← 越低越好")
    lines.append(f"  模板词密度      {a['phrase_density']} /千字")
    lines.append(f"  连接词密度      {a['connective_density']} /千字")
    lines.append(f"  词汇多样度      {a['ttr']}")
    lines.append(f"  段落均匀度CV    {a['para_cv']}")
    lines.append(f"  长逗号链占比    {a['comma_chain_share']}")
    lines.append(f"  破折号密度      {a['emdash_density']} /千字")
    lines.append(f"  排比密度        {a['parallel_density']} /千字")
    lines.append("----------------------------------------------")
    lines.append(f"  AI 痕迹分       {a['score']}   判定：{a['band']}")

    if after:
        d = after["score"] - before["score"]
        arrow = "↓" if d < 0 else ("↑" if d > 0 else "=")
        lines.append("")
        lines.append("处理后")
        lines.append("==============================================")
        lines.append(f"  burstiness(CV)  {after['burstiness_cv']}")
        lines.append(f"  中等句占比      {after['mid_len_share']}")
        lines.append(f"  模板词密度      {after['phrase_density']} /千字")
        lines.append(f"  连接词密度      {after['connective_density']} /千字")
        lines.append(f"  词汇多样度      {after['ttr']}")
        lines.append(f"  长逗号链占比    {after['comma_chain_share']}")
        lines.append(f"  破折号密度      {after['emdash_density']} /千字")
        lines.append("----------------------------------------------")
        lines.append(f"  AI 痕迹分       {after['score']}   判定：{after['band']}")
        lines.append(
            f"  变化            {arrow} {abs(d):.1f} 分（降幅 "
            f"{abs(d) / max(before['score'], 0.1) * 100:.0f}%）"
        )
    return "\n".join(lines)
