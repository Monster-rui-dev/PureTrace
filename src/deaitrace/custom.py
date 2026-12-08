"""
自定义规则加载。

用户不用碰代码，改 custom_rules.txt 就能调词表：
  · 井号开头是整行注释，行尾 # 注释也会自动剥离（可用 \\# 写字面 #）
  · 左边默认按普通文字匹配，re: 开头当正则用
  · 右边用 | 分隔多个候选，留空表示直接删掉
  · 用户规则永远优先于内置规则
"""
from __future__ import annotations

import json
import os
import re
import sys

RULES_NAME = "custom_rules.txt"
SETTINGS_NAME = "settings.json"

TEMPLATE = (
    "# ===== 净痕 Studio · PureTrace 自定义词表 =====\n"
    "#\n"
    "# 改这个文件就能调你的专属词表。保存后：\n"
    "#   · 在软件里点「重载」按钮 —— 立刻生效\n"
    "#   · 或者重开软件 —— 一样生效\n"
    "# 不用重新打包。\n"
    "#\n"
    "# 格式：  要替换的词 => 换成什么1 | 换成什么2\n"
    "#       右边留空       = 直接删掉（连着的逗号也一起清）\n"
    "#       左边写 re: 开头 = 当正则用，可以用 \\1 \\2 引用括号（进阶）\n"
    "#       行尾可以用 # 写注释（字面 # 请写 \\#）\n"
    "#\n"
    "# 三条规矩：\n"
    "#   1. 你自己写的规则永远优先于内置规则，哪怕内置的那条更长\n"
    "#   2. 左边至少两个字，一个字太容易误伤，会被自动跳过\n"
    "#   3. 正则不能匹配空串，否则会把全文吃光，也会被跳过\n"
    "\n\n"
    "# ---- 一、你自己的行业黑话 ----\n"
    "打通 => 连通 | 接上\n"
    "沉淀 => 积累\n"
    "颗粒度 => 细致程度\n"
    "\n\n"
    "# ---- 二、你自己不爱用的口头禅 ----\n"
    "总的来说 => 整体上\n"
    "值得注意的是 => 有一点 | 要看到\n"
    "\n\n"
    "# ---- 三、试试正则（re: 开头）----\n"
    "# re:进行([^，。；的]{2,6}) => \\1\n"
    "\n\n"
    "# ---- 四、只想删掉某个词 ----\n"
    "# 综上 =>\n"
)


def app_dir() -> str:
    """配置与自定义词表存放目录。

    - 源码运行：项目根目录
    - 目录版（同目录含 _internal 或已放 custom_rules.txt）：exe 所在目录
    - 单文件版（--onefile 独立 exe）：%LOCALAPPDATA%\\PureTrace，避免在桌面/下载目录乱吐配置文件
    """
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        if (
            os.path.isdir(os.path.join(exe_dir, "_internal"))
            or os.path.isfile(os.path.join(exe_dir, RULES_NAME))
            or os.path.isfile(os.path.join(exe_dir, SETTINGS_NAME))
        ):
            return exe_dir
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        d = os.path.join(base, "PureTrace")
        try:
            os.makedirs(d, exist_ok=True)
            return d
        except OSError:
            return exe_dir
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def rules_path() -> str:
    return os.path.join(app_dir(), RULES_NAME)


def settings_path() -> str:
    return os.path.join(app_dir(), SETTINGS_NAME)


def load_settings() -> dict:
    """读 settings.json（保存位置等用户偏好），坏文件当没有。"""
    try:
        with open(settings_path(), "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_settings(data: dict) -> None:
    try:
        with open(settings_path(), "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def ensure_template() -> str:
    """规则文件不存在时写一份带说明的模板，返回路径。"""
    p = rules_path()
    if not os.path.exists(p):
        try:
            with open(p, "w", encoding="utf-8", newline="\r\n") as f:
                f.write(TEMPLATE)
        except OSError:
            pass
    return p


def _strip_inline_comment(s: str) -> str:
    """剥离行尾未转义的 # 注释，保留 \\# 为字面 #。"""
    out = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n and s[i + 1] == "#":
            out.append("#")
            i += 2
            continue
        if ch == "#" and (i == 0 or s[i - 1].isspace()):
            break
        out.append(ch)
        i += 1
    return "".join(out).strip()


def parse(text: str) -> tuple[list, list]:
    """解析规则文本，返回 (规则列表, 警告列表)。"""
    rules, warns = [], []
    for no, raw in enumerate(text.splitlines(), 1):
        line = _strip_inline_comment(raw.strip())
        if not line:
            continue
        if "=>" not in line:
            warns.append("第 %d 行缺少 =>，已跳过：%s" % (no, line[:30]))
            continue
        left, right = line.split("=>", 1)
        left = left.strip()
        if not left:
            warns.append("第 %d 行左边为空，已跳过" % no)
            continue

        if left.startswith("re:"):
            pat = left[3:].strip()
            try:
                rx = re.compile(pat)
            except re.error as e:
                warns.append("第 %d 行正则写错了（%s），已跳过" % (no, e))
                continue
            if rx.search(""):
                warns.append("第 %d 行正则能匹配空串，会吃光全文，已跳过" % no)
                continue
        else:
            if len(left) < 2:
                warns.append("第 %d 行左边只有一个字（%s），太容易误伤，已跳过" % (no, left))
                continue
            pat = re.escape(left)

        cands = [c.strip() for c in right.split("|")]
        if not cands:
            cands = [""]
        if all(c == "" for c in cands):
            pat = "(?:%s)[，,；;：:]?\\s*" % pat
        rules.append((pat, cands, 1.0))
    return rules, warns


def read_text(path: str | None = None) -> tuple[str, str]:
    p = path or ensure_template()
    if not os.path.exists(p):
        return "", p
    with open(p, "r", encoding="utf-8-sig", errors="replace") as f:
        return f.read(), p


def save_text(text: str, path: str | None = None) -> tuple[int, list, str]:
    p = path or rules_path()
    with open(p, "w", encoding="utf-8", newline="\r\n") as f:
        f.write(text)
    return install(p)


def install(path: str | None = None) -> tuple[int, list, str]:
    """加载规则文件并装进替换引擎，返回 (条数, 警告, 路径)。"""
    from . import textops

    p = path or ensure_template()
    if not os.path.exists(p):
        textops.reload_rules([], "无自定义规则")
        return 0, [], p
    try:
        with open(p, "r", encoding="utf-8-sig", errors="replace") as f:
            text = f.read()
    except OSError as e:
        return 0, ["读不了规则文件：%s" % e], p
    rules, warns = parse(text)
    textops.reload_rules(rules, os.path.basename(p))
    return len(rules), warns, p
