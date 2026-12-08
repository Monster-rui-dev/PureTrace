"""
源代码与网页去 AI 痕迹引擎（全主流编程语言 + HTML/CSS/Vue/Svelte/PHP/SQL/Shell 等）。

处理原则：只做不改变程序行为的表层手术：
  · 按语言家族精准词法扫描（C 系 / Python / HTML 多上下文 / CSS / PHP / Shell /
    PowerShell / SQL / Lua / MATLAB / LaTeX / Batch / VB / Lisp 等）
  · 删 AI 自报注释、AI 分节横幅注释（===== / -----）、复读注释、中英文模板废话注释
  · 清理网页中的 AI 平台指纹（如飞书妙搭字体镜像域名、generator meta、平台 data-* 属性）
  · 无损剥离 HTML/CSS/SVG 内嵌 data:image Base64 图片中的 EXIF/XMP/Photoshop/C2PA 元数据
  · 可选：安全缩减 C 系 / JS 函数局部变量与参数长命名（严格排除关键字、类成员与类型名）
  · 原文兜底组装：字符串、保留注释、预处理指令、标签与样式一律原样保留，绝不破坏语法
"""
from __future__ import annotations

import base64
import random
import re

from . import mediaops

EXT_TO_SPEC: dict[str, tuple[str, str]] = {
    '.html': ('html', 'html'),
    '.htm': ('html', 'html'),
    '.xhtml': ('html', 'html'),
    '.vue': ('html', 'vue'),
    '.svelte': ('html', 'svelte'),
    '.astro': ('html', 'astro'),
    '.xml': ('html', 'xml'),
    '.svg': ('html', 'svg'),
    '.jsp': ('html', 'jsp'),
    '.ejs': ('html', 'ejs'),
    '.hbs': ('html', 'hbs'),
    '.twig': ('html', 'twig'),

    '.php': ('php', 'php'),
    '.phtml': ('php', 'php'),

    '.css': ('css', 'css'),
    '.scss': ('css', 'scss'),
    '.sass': ('css', 'scss'),
    '.less': ('css', 'less'),
    '.styl': ('css', 'styl'),

    '.c': ('c-like', 'c'),
    '.cc': ('c-like', 'cpp'),
    '.cpp': ('c-like', 'cpp'),
    '.cxx': ('c-like', 'cpp'),
    '.h': ('c-like', 'cpp'),
    '.hpp': ('c-like', 'cpp'),
    '.hh': ('c-like', 'cpp'),
    '.ino': ('c-like', 'cpp'),
    '.java': ('c-like', 'java'),
    '.cs': ('c-like', 'cs'),
    '.js': ('c-like', 'js'),
    '.mjs': ('c-like', 'js'),
    '.cjs': ('c-like', 'js'),
    '.ts': ('c-like', 'ts'),
    '.mts': ('c-like', 'ts'),
    '.cts': ('c-like', 'ts'),
    '.jsx': ('c-like', 'js'),
    '.tsx': ('c-like', 'ts'),
    '.go': ('c-like', 'go'),
    '.rs': ('c-like', 'rs'),
    '.kt': ('c-like', 'kt'),
    '.kts': ('c-like', 'kt'),
    '.swift': ('c-like', 'swift'),
    '.dart': ('c-like', 'dart'),
    '.scala': ('c-like', 'scala'),
    '.groovy': ('c-like', 'groovy'),
    '.gradle': ('c-like', 'groovy'),
    '.mm': ('c-like', 'objc'),
    '.zig': ('c-like', 'zig'),
    '.sol': ('c-like', 'sol'),
    '.proto': ('c-like', 'proto'),
    '.v': ('c-like', 'v'),

    '.py': ('python', 'python'),
    '.pyw': ('python', 'python'),
    '.pyi': ('python', 'python'),

    '.sh': ('shell', 'sh'),
    '.bash': ('shell', 'sh'),
    '.zsh': ('shell', 'sh'),
    '.fish': ('shell', 'sh'),
    '.ksh': ('shell', 'sh'),
    '.ps1': ('shell', 'ps1'),
    '.psm1': ('shell', 'ps1'),
    '.psd1': ('shell', 'ps1'),
    '.rb': ('shell', 'rb'),
    '.rake': ('shell', 'rb'),
    '.pl': ('shell', 'pl'),
    '.pm': ('shell', 'pl'),
    '.r': ('shell', 'r'),
    '.jl': ('shell', 'jl'),
    '.ex': ('shell', 'ex'),
    '.exs': ('shell', 'ex'),
    '.nim': ('shell', 'nim'),
    '.yaml': ('shell', 'yaml'),
    '.yml': ('shell', 'yaml'),
    '.toml': ('shell', 'toml'),
    '.cmake': ('shell', 'cmake'),
    '.mk': ('shell', 'mk'),
    '.dockerfile': ('shell', 'sh'),

    '.sql': ('sql', 'sql'),
    '.lua': ('sql', 'lua'),
    '.hs': ('sql', 'hs'),
    '.elm': ('sql', 'hs'),
    '.ada': ('sql', 'sql'),
    '.vhd': ('sql', 'sql'),
    '.vhdl': ('sql', 'sql'),

    '.m': ('auto_m', 'm'),
    '.tex': ('matlab', 'tex'),
    '.erl': ('matlab', 'erl'),
    '.hrl': ('matlab', 'erl'),
    '.pro': ('matlab', 'erl'),

    '.bat': ('batch', 'bat'),
    '.cmd': ('batch', 'bat'),

    '.vb': ('vb', 'vb'),
    '.vbs': ('vb', 'vb'),
    '.bas': ('vb', 'vb'),

    '.lisp': ('lisp', 'lisp'),
    '.lsp': ('lisp', 'lisp'),
    '.clj': ('lisp', 'clj'),
    '.cljs': ('lisp', 'clj'),
    '.scm': ('lisp', 'lisp'),
    '.rkt': ('lisp', 'lisp'),
    '.asm': ('lisp', 'asm'),
    '.s': ('lisp', 'asm'),
    '.ahk': ('lisp', 'ahk'),
    '.ini': ('lisp', 'ini'),
    '.conf': ('shell', 'conf'),
}

CODE_EXT: set[str] = set(EXT_TO_SPEC.keys())

LANG_LABELS: dict[str, str] = {
    'html': 'HTML / 网页 (Vue·Svelte·SVG)',
    'css': 'CSS / SCSS / Less',
    'php': 'PHP',
    'c-like': 'C / C++ / Java / JS / TS / Go / Rust',
    'python': 'Python',
    'shell': 'Shell / PowerShell / Ruby / R / YAML',
    'sql': 'SQL / Lua / Haskell',
    'matlab': 'MATLAB / LaTeX / Erlang',
    'batch': 'Batch (.bat / .cmd)',
    'vb': 'VB / VBScript',
    'lisp': 'Lisp / Clojure / 汇编',
}

_LANG_ALIASES: dict[str, tuple[str, str]] = {
    'c-like': ('c-like', 'cpp'),
    'clike': ('c-like', 'cpp'),
    'cpp': ('c-like', 'cpp'),
    'c': ('c-like', 'c'),
    'java': ('c-like', 'java'),
    'cs': ('c-like', 'cs'),
    'csharp': ('c-like', 'cs'),
    'js': ('c-like', 'js'),
    'javascript': ('c-like', 'js'),
    'ts': ('c-like', 'ts'),
    'typescript': ('c-like', 'ts'),
    'go': ('c-like', 'go'),
    'rust': ('c-like', 'rs'),
    'rs': ('c-like', 'rs'),
    'swift': ('c-like', 'swift'),
    'kotlin': ('c-like', 'kt'),
    'dart': ('c-like', 'dart'),
    'python': ('python', 'python'),
    'py': ('python', 'python'),
    'html': ('html', 'html'),
    'htm': ('html', 'html'),
    'web': ('html', 'html'),
    'vue': ('html', 'vue'),
    'svelte': ('html', 'svelte'),
    'xml': ('html', 'xml'),
    'svg': ('html', 'svg'),
    'css': ('css', 'css'),
    'scss': ('css', 'scss'),
    'less': ('css', 'less'),
    'php': ('php', 'php'),
    'shell': ('shell', 'sh'),
    'sh': ('shell', 'sh'),
    'bash': ('shell', 'sh'),
    'ps1': ('shell', 'ps1'),
    'powershell': ('shell', 'ps1'),
    'ruby': ('shell', 'rb'),
    'rb': ('shell', 'rb'),
    'perl': ('shell', 'pl'),
    'r': ('shell', 'r'),
    'yaml': ('shell', 'yaml'),
    'toml': ('shell', 'toml'),
    'hash': ('shell', 'sh'),
    'sql': ('sql', 'sql'),
    'lua': ('sql', 'lua'),
    'haskell': ('sql', 'hs'),
    'matlab': ('matlab', 'matlab'),
    'latex': ('matlab', 'tex'),
    'tex': ('matlab', 'tex'),
    'batch': ('batch', 'bat'),
    'bat': ('batch', 'bat'),
    'vb': ('vb', 'vb'),
    'vbs': ('vb', 'vb'),
    'lisp': ('lisp', 'lisp'),
    'asm': ('lisp', 'asm'),
}

_KEYWORDS = {
    'as', 'do', 'fn', 'if', 'in', 'is', 'or', 'and', 'any', 'asm', 'cls', 'def',
    'del', 'for', 'fun', 'get', 'int', 'len', 'let', 'map', 'new', 'not', 'out',
    'pub', 'ref', 'set', 'try', 'val', 'var', 'xor', 'None', 'True', 'auto',
    'bool', 'byte', 'case', 'chan', 'char', 'elif', 'else', 'enum', 'from',
    'func', 'goto', 'impl', 'lock', 'long', 'make', 'null', 'pass', 'self',
    'this', 'true', 'type', 'void', 'with', 'False', 'async', 'await', 'bitor',
    'break', 'catch', 'class', 'compl', 'const', 'defer', 'event', 'false',
    'final', 'float', 'match', 'never', 'or_eq', 'print', 'raise', 'range',
    'short', 'super', 'throw', 'union', 'using', 'while', 'yield', 'and_eq',
    'assert', 'bitand', 'delete', 'double', 'export', 'extern', 'friend',
    'global', 'import', 'inline', 'lambda', 'module', 'not_eq', 'number',
    'params', 'public', 'record', 'return', 'sealed', 'select', 'signed',
    'sizeof', 'static', 'string', 'struct', 'switch', 'typeid', 'typeof',
    'window', 'xor_eq', 'alignas', 'alignof', 'boolean', 'char8_t', 'concept',
    'console', 'default', 'extends', 'foreach', 'mutable', 'nullptr', 'package',
    'partial', 'private', 'typedef', 'unknown', 'virtual', 'wchar_t', 'abstract',
    'char16_t', 'char32_t', 'co_await', 'co_yield', 'continue', 'decltype',
    'delegate', 'document', 'explicit', 'function', 'internal', 'noexcept',
    'nonlocal', 'operator', 'override', 'readonly', 'register', 'requires',
    'template', 'typename', 'unsigned', 'volatile', 'arguments', 'co_return',
    'consteval', 'constexpr', 'constinit', 'interface', 'namespace', 'protected',
    'undefined', 'const_cast', 'implements', 'instanceof', 'static_cast',
    'dynamic_cast', 'thread_local', 'static_assert', 'reinterpret_cast',
}

_TYPE_KEYWORDS = {
    'int', 'let', 'var', 'auto', 'bool', 'byte', 'char', 'long', 'const',
    'float', 'short', 'double', 'int8_t', 'number', 'signed', 'size_t',
    'string', 'boolean', 'char8_t', 'int16_t', 'int32_t', 'int64_t', 'ssize_t',
    'uint8_t', 'wchar_t', 'char16_t', 'char32_t', 'intptr_t', 'uint16_t',
    'uint32_t', 'uint64_t', 'unsigned', 'ptrdiff_t', 'uintptr_t',
}

_MARKERS = [
    'generated by',
    'chatgpt',
    'copilot',
    'gpt-4',
    'gpt4',
    'gpt-5',
    'openai',
    'claude',
    'anthropic',
    'cursor ai',
    'ai assistant',
    'ai-generated',
    'auto-generated',
    'autogenerated',
    'written by ai',
    'gemini',
    'codex',
    'deepseek',
    'doubao',
    '豆包',
    'kimi',
    'moonshot',
    'qwen',
    '通义',
    '千问',
    '文心一言',
    'ernie',
    '智谱',
    'chatglm',
    'glm-4',
    'coze',
    '扣子',
    'miaoda',
    '飞书妙搭',
    'trae ai',
    'windsurf',
    'bolt.new',
    'lovable',
    'v0.dev',
    'manus',
    'devin',
    'codeium',
    'tabnine',
    'cline',
    '由 ai 生成',
    '由ai生成',
    'ai 生成',
    'ai生成',
    '人工智能生成',
    '大模型生成',
]

_WEB_URL_REWRITES = [
    (
        re.compile(r'https?://(?:cdn\.)?miaoda\.feishu\.cn/fonts/', re.I),
        'https://fonts.googleapis.com/',
        '替换飞书妙搭字体域名为标准 Google Fonts',
    ),
]

_AI_PLATFORM_DOMAINS = [
    'miaoda.feishu.cn',
    'bolt.new',
    'lovable.dev',
    'lovable.app',
    'v0.dev',
    'v0.app',
    'coze.cn',
    'manus.space',
    'manus.im',
    'trae.ai',
    'cursor.sh',
    'replit.dev',
    'cdn.oaistatic.com',
    'oaiusercontent.com',
]

_AI_UTM_PARAM_RE = re.compile(
    r"([?&])(?:utm_source|utm_medium|ref)="
    r"(?:chatgpt\.com|openai(?:\.com)?|claude(?:\.ai)?|perplexity(?:\.ai)?"
    r"|copilot|deepseek|kimi|doubao|gemini|v0\.dev|bolt\.new"
    r"|lovable(?:\.dev|\.app)?)"
    r"(?:&|$|(?=['\"\s<>#]))",
    re.I,
)

_AI_META_GENERATOR_RE = re.compile(
    r"""(?im)^[ \t]*<meta\b[^>]*\bname\s*=\s*["']generator["'][^>]*>[ \t]*\r?\n?"""
)

_AI_META_KEYWORDS = (
    'miaoda', 'feishu', 'bolt', 'lovable', 'v0', 'cursor', 'trae', 'windsurf',
    'coze', 'manus', 'chatgpt', 'openai', 'claude', 'anthropic', 'gemini',
    'deepseek', 'doubao', 'kimi', 'qwen', 'gpt', 'replit', 'devin', 'ai',
)

_AI_DATA_ATTR_RE = re.compile(
    r"""\s+data-(?:miaoda|bolt|v0|lovable|cursor|trae|coze|manus|ai-generated"""
    r"""|component-path|component-line|component-file)(?:-[a-z0-9_-]+)?"""
    r"""(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+))?""",
    re.I,
)

_AI_BANNER_RE = re.compile(r'(?:={3,}|-{4,}|\*{4,}|~{4,}|#{4,}|─{3,}|━{3,}|—{3,})')

_PROTECTED_COMMENT_RE = re.compile(
    r'(?i)(?:^\s*!|spdx-license-identifier|\bcopyright\b|\blicense\b'
    r'|coding[:=]\s*[-\w.]+|eslint-|@ts-|prettier-|noqa|type:\s*ignore'
    r'|pylint:|mypy:|nolint|clang-format|shellcheck|pragma\b|go:build'
    r'|go:embed|\+build|sourceMappingURL|@charset|///\s*<reference'
    r'|^\[if\s|^\[endif)'
)

_AI_COMMENT_RE = [
    r'^this (?:function|class|method|struct|constructor|destructor|loop|module|file|namespace|section|helper|script|component|style|query)',
    r'is responsible for',
    r'in order to',
    r'ensures that',
    r'^note that',
    r'please note',
    r'^the following (?:function|class|method|code|section|styles?)',
    r'^we (?:then|first|next|finally|now)',
    r'^first,? we',
    r'^next,? we',
    r'^finally,? we',
    r'^now we',
    r"^let'?s ",
    r'^helper (?:function|method)',
    r'^this helper',
    r'^utility (?:function|method)',
    r'^initialize (?:the|all)\b',
    r'^define (?:the|all)\b',
    r'^handle (?:the|all)\b',
    r'^render (?:the|all)\b',
    r'^(?:此|该|本)(?:函数|方法|类|模块|组件|文件|脚本|结构体|接口|样式|查询)(?:用于|负责|实现|用来|提供)',
    r'^(?:以下|下面)(?:代码|函数|方法|部分|样式|脚本)(?:用于|实现|定义|负责)',
    r'^(?:注意|请注意|提示|说明)[:：]',
    r'^(?:首先|接下来|然后|最后|第一步|第二步|第三步|步骤\s*\d+)[，,：:\s]',
    r'^(?:辅助|工具)(?:函数|方法|类)',
    r'^用于(?:实现|处理|计算|获取|设置|初始化|验证|渲染|控制|管理)',
    r'^确保(?:在|所有|每个|页面|数据)',
]

ABBR = {
    'number': 'num',
    'count': 'cnt',
    'total': 'tot',
    'calculate': 'calc',
    'compute': 'calc',
    'result': 'res',
    'value': 'val',
    'values': 'vals',
    'index': 'idx',
    'indices': 'idxs',
    'length': 'len',
    'current': 'cur',
    'previous': 'prev',
    'maximum': 'max',
    'minimum': 'min',
    'average': 'avg',
    'initialize': 'init',
    'initialise': 'init',
    'configuration': 'cfg',
    'config': 'cfg',
    'temporary': 'tmp',
    'buffer': 'buf',
    'message': 'msg',
    'function': 'fn',
    'argument': 'arg',
    'arguments': 'args',
    'parameter': 'param',
    'parameters': 'params',
    'return': 'ret',
    'string': 'str',
    'element': 'el',
    'elements': 'els',
    'item': 'it',
    'items': 'its',
    'size': 'sz',
    'position': 'pos',
    'begin': 'beg',
    'window': 'win',
    'object': 'obj',
    'source': 'src',
    'destination': 'dst',
    'target': 'tgt',
    'pointer': 'ptr',
    'reference': 'ref',
    'content': 'cont',
    'data': 'data',
    'list': 'lst',
    'vector': 'vec',
    'dictionary': 'dict',
    'thread': 'thr',
    'status': 'st',
    'error': 'err',
    'exception': 'exc',
    'request': 'req',
    'response': 'resp',
    'process': 'proc',
    'execute': 'exec',
    'accumulate': 'acc',
    'iteration': 'iter',
    'iterator': 'it',
    'condition': 'cond',
    'variable': 'var',
    'first': 'fst',
    'second': 'snd',
    'third': 'thd',
    'left': 'lft',
    'right': 'rgt',
    'input': 'inp',
    'output': 'out',
    'outputs': 'outs',
    'summation': 'sum',
    'multiply': 'mul',
    'divide': 'div',
    'subtract': 'sub',
    'addition': 'add',
    'difference': 'diff',
    'product': 'prod',
    'operation': 'op',
    'operator': 'op',
    'check': 'chk',
    'validate': 'val',
    'validation': 'vald',
    'student': 'stu',
    'record': 'rec',
    'manager': 'mgr',
    'collection': 'col',
    'library': 'lib',
    'interface': 'ifc',
    'directory': 'dir',
    'file': 'file',
    'name': 'name',
    'score': 'score',
}

_STD_TYPES = {
    'map', 'set', 'pair', 'array', 'deque', 'queue', 'stack', 'tuple',
    'string', 'vector', 'fstream', 'istream', 'ostream', 'sstream', 'wstring',
    'function', 'ifstream', 'ofstream', 'optional', 'weak_ptr', 'shared_ptr',
    'unique_ptr', 'string_view', 'stringstream', 'unordered_map',
}

_RENAME_RESERVED = {
    'abs', 'cos', 'div', 'end', 'err', 'exp', 'log', 'max', 'min', 'pow',
    'ref', 'rem', 'sin', 'sum', 'tan', 'top', 'val', 'copy', 'data', 'find',
    'free', 'hash', 'left', 'less', 'list', 'move', 'name', 'next', 'open',
    'plus', 'prev', 'rank', 'size', 'sort', 'time', 'begin', 'close', 'count',
    'equal', 'event', 'fetch', 'index', 'right', 'status', 'distance',
}

_DATA_URI_RE = re.compile(
    r'data:image/(jpeg|jpg|png|webp);base64,([A-Za-z0-9+/=\r\n]{64,})',
    re.I,
)


def _extract_data_uris(code: str) -> tuple[str, list[dict]]:
    """把超长 data:image Base64 暂替成短占位符，既提速 40x 又避免词法误判。"""
    items = []

    def _repl(m: re.Match) -> str:
        idx = len(items)
        token = f'__DEAI_DATAURI_{idx}__'
        items.append({
            'token': token,
            'fmt': m.group(1).lower(),
            'b64': m.group(2),
            'raw_match': m.group(0),
        })
        return token

    compact = _DATA_URI_RE.sub(_repl, code)
    return compact, items


def _marker_in_text(marker: str, low_text: str) -> bool:
    """对纯英文/数字短词按词边界匹配，避免 cline 误命中 baseline、manus 误命中 manuscript。"""
    if marker.isascii() and marker[0].isalnum() and marker[-1].isalnum():
        return bool(re.search(r'(?<![a-z0-9])' + re.escape(marker) + r'(?![a-z0-9])', low_text))
    return marker in low_text


def _extract_image_meta_bytes(raw: bytes, fmt: str) -> tuple[bytes, list[str]]:
    """仅提取图片元数据段字节（排除压缩像素熵流，避免 4 字节随机碰撞如 sora/flux）。"""
    meta = bytearray()
    removed = []
    try:
        if fmt in ('jpeg', 'jpg') or raw[:2] == b'\xff\xd8':
            segs = mediaops._jpeg_segments(raw)
            names = {
                225: 'APP1(EXIF/XMP)',
                235: 'APP11(JUMBF/C2PA)',
                237: 'APP13(IPTC/Photoshop)',
                254: 'COM',
                227: 'APP3',
                229: 'APP5',
                231: 'APP7',
                233: 'APP9',
                239: 'APP15',
            }
            for marker, payload in segs:
                if marker in names:
                    removed.append(names[marker])
                    if payload:
                        meta += payload
        elif fmt == 'png' or raw[:8] == b'\x89PNG\r\n\x1a\n':
            i, n = 8, len(raw)
            while i + 12 <= n:
                length = int.from_bytes(raw[i:i + 4], 'big')
                ctype = raw[i + 4:i + 8]
                end = i + 12 + length
                if end > n:
                    break
                if ctype in mediaops.PNG_DROP:
                    removed.append(ctype.decode('latin-1'))
                    meta += raw[i + 8:i + 8 + length]
                i = end
                if ctype == b'IEND':
                    break
        elif fmt == 'webp' or (raw[:4] == b'RIFF' and raw[8:12] == b'WEBP'):
            i, n = 12, len(raw)
            while i + 8 <= n:
                fourcc = raw[i:i + 4]
                size = int.from_bytes(raw[i + 4:i + 8], 'little')
                step = 8 + size + (size & 1)
                if i + 8 + size > n:
                    break
                if fourcc in (b'EXIF', b'XMP ', b'C2PA', b'JUMB'):
                    removed.append(fourcc.decode('latin-1').strip())
                    meta += raw[i + 8:i + 8 + size]
                i += step
    except Exception:
        pass
    return bytes(meta), removed


def _inspect_embedded_images(items: list[dict]) -> dict:
    """快速探测内嵌 Base64 图片中含元数据或 AI 指纹的数量（仅查元数据段）。"""
    meta_count = 0
    ai_count = 0
    segments_all = set()
    for it in items:
        try:
            raw = base64.b64decode(re.sub(r'\s+', '', it['b64']), validate=False)
        except Exception:
            continue
        meta_bytes, removed = _extract_image_meta_bytes(raw, it['fmt'])
        if not removed:
            continue
        meta_count += 1
        segments_all.update(removed)
        low = meta_bytes.lower()
        if any(s.encode() in low for s in mediaops.AI_SOFTWARE) or any(
            t.lower() in low for t in mediaops.AI_SOURCE_TAGS
        ):
            ai_count += 1
    return {
        'total': len(items),
        'with_meta': meta_count,
        'with_ai': ai_count,
        'segments': sorted(segments_all),
    }


def _scrub_embedded_images(items: list[dict]) -> tuple[dict[str, str], dict]:
    """对内嵌 data:image Base64 图片执行严格无损元数据段剥离。"""
    repl_map = {}
    cleaned = 0
    bytes_saved = 0
    removed_segs = set()
    for it in items:
        token = it['token']
        orig_full = it['raw_match']
        fmt = it['fmt']
        try:
            raw = base64.b64decode(re.sub(r'\s+', '', it['b64']), validate=False)
            stripped = raw
            removed = []
            if fmt in ('jpeg', 'jpg') or raw[:2] == b'\xff\xd8':
                stripped, removed = mediaops.strip_jpeg(raw)
                stripped, r2 = mediaops.strip_jpeg(stripped)
                removed += r2
            elif fmt == 'png' or raw[:8] == b'\x89PNG\r\n\x1a\n':
                stripped, removed = mediaops.strip_png(raw)
            elif fmt == 'webp' or (raw[:4] == b'RIFF' and raw[8:12] == b'WEBP'):
                stripped, removed = mediaops.strip_webp(raw)

            if removed and stripped and len(stripped) < len(raw):
                new_b64 = base64.b64encode(stripped).decode('ascii')
                repl_map[token] = f'data:image/{fmt};base64,{new_b64}'
                cleaned += 1
                bytes_saved += len(raw) - len(stripped)
                removed_segs.update(removed)
            else:
                repl_map[token] = orig_full
        except Exception:
            repl_map[token] = orig_full
    summary = {
        'total': len(items),
        'cleaned': cleaned,
        'bytes_saved': bytes_saved,
        'segments': sorted(removed_segs),
    }
    return repl_map, summary


def _restore_data_uris(text: str, repl_map: dict[str, str]) -> str:
    if not repl_map:
        return text
    return re.sub(
        r'__DEAI_DATAURI_(\d+)__',
        lambda m: repl_map.get(m.group(0), m.group(0)),
        text,
    )


def _fold_placeholder(fmt: str, b64: str, index: int = 0) -> str:
    """折叠占位符。

    必须带序号：两张同格式、四舍五入到 0.1KB 相同的图片，占位符原本完全一样，
    删掉第一张时会把第一张的 Base64 塞到第二张的位置，还原顺序也会错位。
    """
    kb = len(b64) * 3 / 4 / 1024
    no = f' #{index}' if index else ''
    return (
        f'data:image/{fmt};base64,[...已折叠'
        f'{no} · {kb:.1f}KB 内嵌图片，导出/复制时完整保留...]'
    )


def fold_items(code: str, min_len: int = 256) -> list[dict]:
    """折叠占位符 ↔ 原始 data URI 的对照表（编号与 collapse_data_uris 完全一致）。

    前端在编辑框里随手改一个字后，用这张表把占位符换回原始 Base64，
    避免旧版那种「一编辑 → 图片变占位符 → 存盘/预览就坏了」。
    """
    items = []
    idx = 0
    for m in _DATA_URI_RE.finditer(code):
        b64 = m.group(2)
        if len(b64) < min_len:
            continue
        idx += 1
        items.append({
            'placeholder': _fold_placeholder(m.group(1), b64, idx),
            'index': idx,
            'kbytes': round(len(b64) * 3 / 4 / 1024, 1),
            'original': m.group(0),
        })
    return items


def collapse_data_uris(code: str, min_len: int = 256) -> str:
    """将超大内嵌 Base64 折叠为人类可读占位文本，供前端编辑器流畅预览。"""
    seq = [0]

    def _fold(m: re.Match) -> str:
        b64 = m.group(2)
        if len(b64) < min_len:
            return m.group(0)
        seq[0] += 1
        return _fold_placeholder(m.group(1), b64, seq[0])

    return _DATA_URI_RE.sub(_fold, code)


def detect_lang(code: str, lang: str = 'auto') -> tuple[str, str]:
    """返回 (family, sublang)。"""
    raw_l = (lang or 'auto').strip().lower()
    if raw_l.startswith('.'):
        spec = EXT_TO_SPEC.get(raw_l)
        if spec:
            if spec[0] == 'auto_m':
                if re.search(r'(?m)^\s*(?:@interface|@implementation|#import|//)', code):
                    return ('c-like', 'objc')
                return ('matlab', 'matlab')
            return spec
    key = raw_l.lstrip('.')
    if key in _LANG_ALIASES:
        return _LANG_ALIASES[key]
    if f'.{key}' in EXT_TO_SPEC:
        spec = EXT_TO_SPEC[f'.{key}']
        if spec[0] != 'auto_m':
            return spec

    sample = code[:40000]

    if '<?php' in sample.lower() or '<?=' in sample:
        return ('php', 'php')

    if re.search(
        r'(?i)(?:<!doctype\s+html|<html\b|<head\b|<body\b|<template\b|<svg\b|<style\b|<script\b|<!--[\s\S]*?-->)',
        sample,
    ):
        if re.search(
            r'(?i)<(?:!doctype|html|head|body|div|section|header|nav|main|template|svg|xml|style|script)\b',
            sample,
        ):
            return ('html', 'html')

    has_css_rule = bool(
        re.search(
            r'(?m)(?:@media|@keyframes|:root\s*\{|(?:background|color|display|font-family|margin|padding|grid-template)\s*:)',
            sample,
        )
    )
    has_js_or_c_kw = bool(
        re.search(
            r'\b(?:function|class|struct|namespace|public|private|int|void|return|def|import)\b',
            sample,
        )
    )
    if has_css_rule and not has_js_or_c_kw and '{' in sample and '}' in sample:
        if re.search(r'(?m)^\s*//|\$[a-zA-Z_-]+\s*:', sample):
            return ('css', 'scss')
        return ('css', 'css')

    if re.search(r'(?im)^\s*(?:@echo\s+off|setlocal\b|endlocal\b|rem\s+|::)', sample):
        return ('batch', 'bat')

    if re.search(
        r'(?im)^\s*(?:SELECT|CREATE\s+(?:TABLE|VIEW|INDEX|DATABASE)|INSERT\s+INTO|ALTER\s+TABLE|UPDATE\s+\w+\s+SET|WITH\s+\w+\s+AS)\b',
        sample,
    ):
        return ('sql', 'sql')
    if (
        re.search(r'(?m)--\[\[|^\s*local\s+\w+\s*=|^\s*function\s+[\w.:]+\s*\([^)]*\)\s*$', sample)
        and '\nend' in sample
    ):
        return ('sql', 'lua')

    if re.search(
        r'(?m)^\s*using\s+System(?:\.\w+)*\s*;|\bConsole\.(?:WriteLine|ReadLine)\s*\(',
        sample,
    ):
        return ('c-like', 'cs')
    if re.search(
        r'\bSystem\.out\.|\bimport\s+(?:static\s+)?(?:java|javax)\.|\bpublic\s+(?:final\s+|abstract\s+)?class\s+\w+',
        sample,
    ):
        return ('c-like', 'java')

    has_py = bool(
        re.search(
            r'(?m)^\s*(?:def\s+\w+\s*\(|class\s+\w+.*:|from\s+[\w.]+\s+import\b|import\s+\w+)',
            sample,
        )
    )
    has_c = (
        bool(re.search(r'(?m)^\s*#\s*(?:include|define|ifdef|ifndef|pragma)\b', sample))
        or ('//' in sample and ';' in sample)
    )
    if has_py and not has_c:
        return ('python', 'python')

    if re.search(
        r'(?i)<#[\s\S]*?#>|\b(?:Write-Host|Write-Output|Get-ChildItem|Param\s*\()|\$env:',
        sample,
    ):
        return ('shell', 'ps1')
    if re.search(r'(?m)^#!\s*/.*(?:sh|bash|zsh|ruby|perl|env\s+(?:bash|sh|ruby|perl))', sample):
        return ('shell', 'sh')
    if (
        re.search(r'(?m)^\s*#\s*(?!include|define|ifdef|ifndef|endif|elif|else|pragma|undef|if\b)', sample)
        and ';' not in sample
        and '{' not in sample
    ):
        if re.search(r'(?m)^\s*[\w-]+\s*:\s*\S+', sample) and not re.search(r'(?m)^\s*def\s+', sample):
            return ('shell', 'yaml')
        return ('python', 'python')

    if re.search(r'\\documentclass|\\begin\{|\\section\{', sample):
        return ('matlab', 'tex')
    if re.search(r'(?m)^\s*%[^\n]+', sample) and not has_c and '{' not in sample:
        return ('matlab', 'matlab')

    if re.search(r'(?im)^\s*(?:Public\s+|Private\s+)?(?:Sub|Function)\s+\w+.*$', sample) and re.search(
        r'(?im)^\s*End\s+(?:Sub|Function)\b', sample
    ):
        return ('vb', 'vb')

    if re.search(r'(?m)^\s*\((?:defun|defn|define|ns|let)\s+', sample):
        return ('lisp', 'lisp')

    if re.search(r"\bfn\s+\w+\s*(?:<[^>]*>)?\s*\(|&'[a-z_]+\b|\blet\s+mut\b", sample):
        return ('c-like', 'rs')
    if re.search(r'(?m)^package\s+\w+\s*$', sample) and re.search(r'\bfunc\s+', sample):
        return ('c-like', 'go')

    if re.search(
        r'\binterface\s+\w+\s*(?:<[^>]*>)?\s*\{|:\s*(?:string|number|boolean|any|unknown)\b[;,\)\]=]|\bas\s+(?:string|number|any)\b',
        sample,
    ):
        return ('c-like', 'ts')
    if re.search(
        r"(?m)\bconsole\.(?:log|error|warn)\s*\(|\bdocument\.(?:querySelector|getElementById|addEventListener)\b|\bmodule\.exports\b|\brequire\s*\(\s*[\"']|=>\s*[{(\[]|\b(?:typeof|instanceof)\s+\w+\s*===?|^\s*(?:export\s+)?(?:let|var)\s+\w+\s*=",
        sample,
    ):
        return ('c-like', 'js')

    return ('c-like', 'cpp')


_SUB_EXT = {
    'objc': '.m',
    'matlab': '.m',
    'php': '.php',
    'html': '.html',
    'scss': '.scss',
    'css': '.css',
    'bat': '.bat',
    'sql': '.sql',
    'lua': '.lua',
    'python': '.py',
    'ps1': '.ps1',
    'sh': '.sh',
    'yaml': '.yaml',
    'tex': '.tex',
    'vb': '.vb',
    'lisp': '.lisp',
    'rs': '.rs',
    'go': '.go',
    'cpp': '.cpp',
    'js': '.js',
    'ts': '.ts',
    'java': '.java',
    'cs': '.cs',
}

_FAMILY_EXT = {
    'html': '.html',
    'css': '.css',
    'php': '.php',
    'python': '.py',
    'batch': '.bat',
    'sql': '.sql',
    'vb': '.vb',
    'lisp': '.lisp',
    'matlab': '.m',
    'c-like': '.cpp',
    'shell': '.sh',
}


def suggest_ext(family: str, sub: str = '') -> str:
    """按检测到的语言给出推荐扩展名（认不出来返回空串）。"""
    sub_ext = _SUB_EXT.get((sub or '').lower())
    if sub_ext:
        return sub_ext
    return _FAMILY_EXT.get(family or '', '')


def _is_cpp_digit_sep(code: str, i: int) -> bool:
    """判断 code[i] == "'" 是否是 C++14 数字分隔符（如 1'000 / 0xFF'AA）。"""
    if i == 0 or i + 1 >= len(code):
        return False
    if not (code[i - 1].isalnum() and code[i + 1].isalnum()):
        return False
    j = i - 1
    while j >= 0 and (code[j].isalnum() or code[j] == "'"):
        j -= 1
    return code[j + 1].isdigit()


def _is_rust_lifetime(code: str, i: int) -> bool:
    """避免把 Rust 生命周期 'a / 'static 当成未闭合字符字面量。"""
    n = len(code)
    if i + 1 >= n:
        return False
    c1 = code[i + 1]
    if not (c1.isalpha() or c1 == '_'):
        return False
    if i + 2 < n and code[i + 2] == "'":
        return False
    return True


def _scan_c_like(code: str, sublang: str = 'cpp', base_offset: int = 0):
    """C/C++/Java/C#/JS/TS/Go/Rust/Swift/Kotlin/Dart 扫描器。"""
    out = []
    comments = []
    strings = []
    i, n = 0, len(code)
    state = 'code'
    start = 0
    str3_delim = '"""'
    is_rust = sublang == 'rs'
    is_go = sublang == 'go'
    allow_backtick = sublang in ('js', 'ts', 'go', 'kt', 'cpp', 'c')

    while i < n:
        c = code[i]
        nxt = code[i + 1] if i + 1 < n else ''
        if state == 'code':
            if c == '/' and nxt == '/':
                state, start = 'line', i
                out.extend([' ', ' '])
                i += 2
                continue
            if c == '/' and nxt == '*':
                state, start = 'block', i
                out.extend([' ', ' '])
                i += 2
                continue
            if c == '"' and code[i:i + 3] == '"""':
                state, start, str3_delim = 'str3', i, '"""'
                strings.append([base_offset + i])
                out.extend([' ', ' ', ' '])
                i += 3
                continue
            if c == '"' and not (i > 0 and code[i - 1] == '\\'):
                state, start = 'str', i
                strings.append([base_offset + i])
                out.append(' ')
                i += 1
                continue
            if allow_backtick and c == '`':
                state, start = 'btick', i
                strings.append([base_offset + i])
                out.append(' ')
                i += 1
                continue
            if c == "'":
                if _is_cpp_digit_sep(code, i) or (is_rust and _is_rust_lifetime(code, i)):
                    out.append(c)
                    i += 1
                    continue
                state, start = 'char', i
                strings.append([base_offset + i])
                out.append(' ')
                i += 1
                continue
            out.append(c)
            i += 1
            continue

        if state == 'line':
            if c == '\n':
                comments.append((base_offset + start, base_offset + i, code[start + 2:i].strip(), 'line'))
                out.append('\n')
                state = 'code'
            else:
                out.append(' ')
            i += 1
            continue

        if state == 'block':
            if c == '*' and nxt == '/':
                comments.append((base_offset + start, base_offset + i + 2, code[start + 2:i].strip(), 'block'))
                out.extend([' ', ' '])
                state = 'code'
                i += 2
                continue
            out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

        if state == 'str3':
            if c == '\\' and i + 1 < n:
                out.append(' ')
                out.append('\n' if nxt == '\n' else ' ')
                i += 2
                continue
            if code[i:i + 3] == str3_delim:
                strings[-1].append(base_offset + i + 2)
                out.extend([' ', ' ', ' '])
                state = 'code'
                i += 3
                continue
            out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

        if state == 'btick':
            if not is_go and c == '\\' and i + 1 < n:
                out.append(' ')
                out.append('\n' if nxt == '\n' else ' ')
                i += 2
                continue
            if c == '`':
                strings[-1].append(base_offset + i)
                out.append(' ')
                state = 'code'
            else:
                out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

        if state in ('str', 'char'):
            term = '"' if state == 'str' else "'"
            if c == '\\' and i + 1 < n:
                out.append(' ')
                out.append('\n' if nxt == '\n' else ' ')
                i += 2
                continue
            if c == term:
                strings[-1].append(base_offset + i)
                out.append(' ')
                state = 'code'
            else:
                out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

    if state == 'line':
        comments.append((base_offset + start, base_offset + n, code[start + 2:n].strip(), 'line'))
    elif state == 'block':
        comments.append((base_offset + start, base_offset + n, code[start + 2:n].strip(), 'block'))
    elif state in ('str', 'char', 'str3', 'btick') and strings and len(strings[-1]) == 1:
        strings[-1].append(base_offset + n - 1)

    return ''.join(out), comments, [tuple(s) for s in strings if len(s) == 2]


def _scan_css(code: str, allow_line_comment: bool = False, base_offset: int = 0):
    """CSS / SCSS / Less 扫描器：严格保护 url(...)，纯 CSS 不把 // 当注释。"""
    out = []
    comments = []
    strings = []
    i, n = 0, len(code)
    state = 'code'
    start = 0

    while i < n:
        c = code[i]
        nxt = code[i + 1] if i + 1 < n else ''
        if state == 'code':
            if c == '/' and nxt == '*':
                state, start = 'block', i
                out.extend([' ', ' '])
                i += 2
                continue
            if allow_line_comment and c == '/' and nxt == '/' and (i == 0 or code[i - 1] != ':'):
                state, start = 'line', i
                out.extend([' ', ' '])
                i += 2
                continue
            if (c == 'u' or c == 'U') and code[i:i + 4].lower() == 'url(':
                end_p = code.find(')', i + 4)
                if end_p != -1:
                    chunk = code[i:end_p + 1]
                    strings.append([base_offset + i, base_offset + end_p])
                    out.extend('\n' if ch == '\n' else ' ' for ch in chunk)
                    i = end_p + 1
                    continue
            if c == '"' or c == "'":
                state, start = ('str' if c == '"' else 'char'), i
                strings.append([base_offset + i])
                out.append(' ')
                i += 1
                continue
            out.append(c)
            i += 1
            continue

        if state == 'line':
            if c == '\n':
                comments.append((base_offset + start, base_offset + i, code[start + 2:i].strip(), 'line'))
                out.append('\n')
                state = 'code'
            else:
                out.append(' ')
            i += 1
            continue

        if state == 'block':
            if c == '*' and nxt == '/':
                comments.append((base_offset + start, base_offset + i + 2, code[start + 2:i].strip(), 'block'))
                out.extend([' ', ' '])
                state = 'code'
                i += 2
                continue
            out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

        if state in ('str', 'char'):
            term = '"' if state == 'str' else "'"
            if c == '\\' and i + 1 < n:
                out.append(' ')
                out.append('\n' if nxt == '\n' else ' ')
                i += 2
                continue
            if c == term:
                strings[-1].append(base_offset + i)
                out.append(' ')
                state = 'code'
            else:
                out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

    if state == 'line':
        comments.append((base_offset + start, base_offset + n, code[start + 2:n].strip(), 'line'))
    elif state == 'block':
        comments.append((base_offset + start, base_offset + n, code[start + 2:n].strip(), 'block'))
    elif state in ('str', 'char') and strings and len(strings[-1]) == 1:
        strings[-1].append(base_offset + n - 1)

    return ''.join(out), comments, [tuple(s) for s in strings if len(s) == 2]


def _scan_python(code: str, base_offset: int = 0):
    """Python 扫描器：支持 # 行注释与单/双/三引号字符串。"""
    out = []
    comments = []
    strings = []
    i, n = 0, len(code)
    state = 'code'
    start = 0
    str3_delim = '"""'

    while i < n:
        c = code[i]
        nxt = code[i + 1] if i + 1 < n else ''
        if state == 'code':
            if c == '#':
                state, start = 'line', i
                out.append(' ')
                i += 1
                continue
            if c == '"' and code[i:i + 3] == '"""':
                state, start, str3_delim = 'str3', i, '"""'
                strings.append([base_offset + i])
                out.extend([' ', ' ', ' '])
                i += 3
                continue
            if c == "'" and code[i:i + 3] == "'''":
                state, start, str3_delim = 'str3', i, "'''"
                strings.append([base_offset + i])
                out.extend([' ', ' ', ' '])
                i += 3
                continue
            if c == '"' or c == "'":
                state, start = ('str' if c == '"' else 'char'), i
                strings.append([base_offset + i])
                out.append(' ')
                i += 1
                continue
            out.append(c)
            i += 1
            continue

        if state == 'line':
            if c == '\n':
                comments.append((base_offset + start, base_offset + i, code[start + 1:i].strip(), 'line'))
                out.append('\n')
                state = 'code'
            else:
                out.append(' ')
            i += 1
            continue

        if state == 'str3':
            if c == '\\' and i + 1 < n:
                out.append(' ')
                out.append('\n' if nxt == '\n' else ' ')
                i += 2
                continue
            if code[i:i + 3] == str3_delim:
                strings[-1].append(base_offset + i + 2)
                out.extend([' ', ' ', ' '])
                state = 'code'
                i += 3
                continue
            out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

        if state in ('str', 'char'):
            term = '"' if state == 'str' else "'"
            if c == '\\' and i + 1 < n:
                out.append(' ')
                out.append('\n' if nxt == '\n' else ' ')
                i += 2
                continue
            if c == term:
                strings[-1].append(base_offset + i)
                out.append(' ')
                state = 'code'
            else:
                out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

    if state == 'line':
        comments.append((base_offset + start, base_offset + n, code[start + 1:n].strip(), 'line'))
    elif state in ('str', 'char', 'str3') and strings and len(strings[-1]) == 1:
        strings[-1].append(base_offset + n - 1)

    return ''.join(out), comments, [tuple(s) for s in strings if len(s) == 2]


def _scan_shell(code: str, sublang: str = 'sh', base_offset: int = 0):
    """Shell / PowerShell / Ruby / Perl / R / YAML / TOML / Julia 扫描器。"""
    out = []
    comments = []
    strings = []
    i, n = 0, len(code)
    state = 'code'
    start = 0
    is_ps1 = sublang == 'ps1'
    is_jl = sublang == 'jl'
    is_yaml = sublang in ('yaml', 'toml', 'conf')
    esc_char = '`' if is_ps1 else '\\'

    while i < n:
        c = code[i]
        nxt = code[i + 1] if i + 1 < n else ''
        if state == 'code':
            if is_ps1 and c == '<' and nxt == '#':
                state, start = 'ps_block', i
                out.extend([' ', ' '])
                i += 2
                continue
            if is_jl and c == '#' and nxt == '=':
                state, start = 'jl_block', i
                out.extend([' ', ' '])
                i += 2
                continue
            if c == '#':
                prev = code[i - 1] if i > 0 else '\n'
                if prev in ('\n', '\r', ' ', '\t', ';', '(', '[', '{'):
                    state, start = 'line', i
                    out.append(' ')
                    i += 1
                    continue
            if c == '"' or (c == "'" and not is_yaml):
                state, start = ('str' if c == '"' else 'char'), i
                strings.append([base_offset + i])
                out.append(' ')
                i += 1
                continue
            out.append(c)
            i += 1
            continue

        if state == 'line':
            if c == '\n':
                comments.append((base_offset + start, base_offset + i, code[start + 1:i].strip(), 'line'))
                out.append('\n')
                state = 'code'
            else:
                out.append(' ')
            i += 1
            continue

        if state == 'ps_block':
            if c == '#' and nxt == '>':
                comments.append((base_offset + start, base_offset + i + 2, code[start + 2:i].strip(), 'block'))
                out.extend([' ', ' '])
                state = 'code'
                i += 2
                continue
            out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

        if state == 'jl_block':
            if c == '=' and nxt == '#':
                comments.append((base_offset + start, base_offset + i + 2, code[start + 2:i].strip(), 'block'))
                out.extend([' ', ' '])
                state = 'code'
                i += 2
                continue
            out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

        if state in ('str', 'char'):
            term = '"' if state == 'str' else "'"
            if state == 'str' and c == esc_char and i + 1 < n:
                out.append(' ')
                out.append('\n' if nxt == '\n' else ' ')
                i += 2
                continue
            if c == term:
                strings[-1].append(base_offset + i)
                out.append(' ')
                state = 'code'
            else:
                out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

    if state == 'line':
        comments.append((base_offset + start, base_offset + n, code[start + 1:n].strip(), 'line'))
    elif state in ('ps_block', 'jl_block'):
        comments.append((base_offset + start, base_offset + n, code[start + 2:n].strip(), 'block'))
    elif state in ('str', 'char') and strings and len(strings[-1]) == 1:
        strings[-1].append(base_offset + n - 1)

    return ''.join(out), comments, [tuple(s) for s in strings if len(s) == 2]


def _scan_sql_dash(code: str, sublang: str = 'sql', base_offset: int = 0):
    """SQL / Lua / Haskell（-- 注释系，含 SQL /* */、Lua --[[ ]]、Haskell {- -}）。"""
    out = []
    comments = []
    strings = []
    i, n = 0, len(code)
    state = 'code'
    start = 0
    is_lua = sublang == 'lua'
    is_hs = sublang == 'hs'

    while i < n:
        c = code[i]
        nxt = code[i + 1] if i + 1 < n else ''
        if state == 'code':
            if is_lua and code[i:i + 4] == '--[[':
                state, start = 'lua_block', i
                out.extend([' ', ' ', ' ', ' '])
                i += 4
                continue
            if c == '-' and nxt == '-':
                state, start = 'line', i
                out.extend([' ', ' '])
                i += 2
                continue
            if not is_lua and not is_hs and c == '/' and nxt == '*':
                state, start = 'c_block', i
                out.extend([' ', ' '])
                i += 2
                continue
            if is_hs and c == '{' and nxt == '-':
                state, start = 'hs_block', i
                out.extend([' ', ' '])
                i += 2
                continue
            if c == "'" or c == '"':
                state, start = ('char' if c == "'" else 'str'), i
                strings.append([base_offset + i])
                out.append(' ')
                i += 1
                continue
            out.append(c)
            i += 1
            continue

        if state == 'line':
            if c == '\n':
                comments.append((base_offset + start, base_offset + i, code[start + 2:i].strip(), 'line'))
                out.append('\n')
                state = 'code'
            else:
                out.append(' ')
            i += 1
            continue

        if state == 'c_block':
            if c == '*' and nxt == '/':
                comments.append((base_offset + start, base_offset + i + 2, code[start + 2:i].strip(), 'block'))
                out.extend([' ', ' '])
                state = 'code'
                i += 2
                continue
            out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

        if state == 'lua_block':
            if c == ']' and nxt == ']':
                comments.append((base_offset + start, base_offset + i + 2, code[start + 4:i].strip(), 'block'))
                out.extend([' ', ' '])
                state = 'code'
                i += 2
                continue
            out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

        if state == 'hs_block':
            if c == '-' and nxt == '}':
                comments.append((base_offset + start, base_offset + i + 2, code[start + 2:i].strip(), 'block'))
                out.extend([' ', ' '])
                state = 'code'
                i += 2
                continue
            out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

        if state in ('str', 'char'):
            term = '"' if state == 'str' else "'"
            if c == term and nxt == term and not is_lua:
                out.extend([' ', ' '])
                i += 2
                continue
            if c == '\\' and i + 1 < n:
                out.append(' ')
                out.append('\n' if nxt == '\n' else ' ')
                i += 2
                continue
            if c == term:
                strings[-1].append(base_offset + i)
                out.append(' ')
                state = 'code'
            else:
                out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

    if state == 'line':
        comments.append((base_offset + start, base_offset + n, code[start + 2:n].strip(), 'line'))
    elif state in ('c_block', 'hs_block'):
        comments.append((base_offset + start, base_offset + n, code[start + 2:n].strip(), 'block'))
    elif state == 'lua_block':
        comments.append((base_offset + start, base_offset + n, code[start + 4:n].strip(), 'block'))
    elif state in ('str', 'char') and strings and len(strings[-1]) == 1:
        strings[-1].append(base_offset + n - 1)

    return ''.join(out), comments, [tuple(s) for s in strings if len(s) == 2]


def _scan_percent(code: str, sublang: str = 'matlab', base_offset: int = 0):
    """MATLAB / LaTeX / Erlang（% 注释系）。"""
    out = []
    comments = []
    strings = []
    i, n = 0, len(code)
    state = 'code'
    start = 0
    is_tex = sublang == 'tex'
    is_matlab = sublang == 'matlab'

    while i < n:
        c = code[i]
        nxt = code[i + 1] if i + 1 < n else ''
        if state == 'code':
            if is_matlab and c == '%' and nxt == '{':
                state, start = 'block', i
                out.extend([' ', ' '])
                i += 2
                continue
            if c == '%':
                if is_tex and i > 0 and code[i - 1] == '\\':
                    out.append(c)
                    i += 1
                    continue
                state, start = 'line', i
                out.append(' ')
                i += 1
                continue
            if not is_tex and c == '"':
                state, start = 'str', i
                strings.append([base_offset + i])
                out.append(' ')
                i += 1
                continue
            if is_matlab and c == "'":
                prev = code[i - 1] if i > 0 else ' '
                if prev.isalnum() or prev in (')', ']', '}', '.'):
                    out.append(c)
                    i += 1
                    continue
                state, start = 'char', i
                strings.append([base_offset + i])
                out.append(' ')
                i += 1
                continue
            out.append(c)
            i += 1
            continue

        if state == 'line':
            if c == '\n':
                comments.append((base_offset + start, base_offset + i, code[start + 1:i].strip(), 'line'))
                out.append('\n')
                state = 'code'
            else:
                out.append(' ')
            i += 1
            continue

        if state == 'block':
            if c == '%' and nxt == '}':
                comments.append((base_offset + start, base_offset + i + 2, code[start + 2:i].strip(), 'block'))
                out.extend([' ', ' '])
                state = 'code'
                i += 2
                continue
            out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

        if state in ('str', 'char'):
            term = '"' if state == 'str' else "'"
            if c == term and nxt == term:
                out.extend([' ', ' '])
                i += 2
                continue
            if c == term:
                strings[-1].append(base_offset + i)
                out.append(' ')
                state = 'code'
            else:
                out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

    if state == 'line':
        comments.append((base_offset + start, base_offset + n, code[start + 1:n].strip(), 'line'))
    elif state == 'block':
        comments.append((base_offset + start, base_offset + n, code[start + 2:n].strip(), 'block'))
    elif state in ('str', 'char') and strings and len(strings[-1]) == 1:
        strings[-1].append(base_offset + n - 1)

    return ''.join(out), comments, [tuple(s) for s in strings if len(s) == 2]


def _scan_batch(code: str, base_offset: int = 0):
    """Windows Batch（:: 与 REM 注释）。"""
    out = list(code)
    comments = []
    pos = 0
    for ln in code.splitlines(keepends=True):
        ln_body = ln.rstrip('\r\n')
        m = re.match(r'^([ \t]*)(::|(?i:rem)(?:\s+|$))(.*)$', ln_body)
        if m:
            s = pos + len(m.group(1))
            e = pos + len(ln_body)
            comments.append((base_offset + s, base_offset + e, m.group(3).strip(), 'line'))
            for k in range(s, e):
                out[k] = ' '
        pos += len(ln)
    return ''.join(out), comments, []


def _scan_vb(code: str, base_offset: int = 0):
    """VB / VBScript（' 行注释与 REM 行注释）。"""
    out = []
    comments = []
    strings = []
    i, n = 0, len(code)
    state = 'code'
    start = 0

    while i < n:
        c = code[i]
        nxt = code[i + 1] if i + 1 < n else ''
        if state == 'code':
            if c == "'":
                state, start = 'line', i
                out.append(' ')
                i += 1
                continue
            if c == '"':
                state, start = 'str', i
                strings.append([base_offset + i])
                out.append(' ')
                i += 1
                continue
            out.append(c)
            i += 1
            continue

        if state == 'line':
            if c == '\n':
                comments.append((base_offset + start, base_offset + i, code[start + 1:i].strip(), 'line'))
                out.append('\n')
                state = 'code'
            else:
                out.append(' ')
            i += 1
            continue

        if state == 'str':
            if c == '"' and nxt == '"':
                out.extend([' ', ' '])
                i += 2
                continue
            if c == '"':
                strings[-1].append(base_offset + i)
                out.append(' ')
                state = 'code'
            else:
                out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

    if state == 'line':
        comments.append((base_offset + start, base_offset + n, code[start + 1:n].strip(), 'line'))
    elif state == 'str' and strings and len(strings[-1]) == 1:
        strings[-1].append(base_offset + n - 1)

    return ''.join(out), comments, [tuple(s) for s in strings if len(s) == 2]


def _scan_lisp_semi(code: str, base_offset: int = 0):
    """Lisp / Clojure / Scheme / 汇编 / INI / AutoHotkey（; 注释系）。"""
    out = []
    comments = []
    strings = []
    i, n = 0, len(code)
    state = 'code'
    start = 0

    while i < n:
        c = code[i]
        nxt = code[i + 1] if i + 1 < n else ''
        if state == 'code':
            if c == ';':
                state, start = 'line', i
                out.append(' ')
                i += 1
                continue
            if c == '"':
                state, start = 'str', i
                strings.append([base_offset + i])
                out.append(' ')
                i += 1
                continue
            out.append(c)
            i += 1
            continue

        if state == 'line':
            if c == '\n':
                comments.append((base_offset + start, base_offset + i, code[start + 1:i].strip(), 'line'))
                out.append('\n')
                state = 'code'
            else:
                out.append(' ')
            i += 1
            continue

        if state == 'str':
            if c == '\\' and i + 1 < n:
                out.append(' ')
                out.append('\n' if nxt == '\n' else ' ')
                i += 2
                continue
            if c == '"':
                strings[-1].append(base_offset + i)
                out.append(' ')
                state = 'code'
            else:
                out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

    if state == 'line':
        comments.append((base_offset + start, base_offset + n, code[start + 1:n].strip(), 'line'))
    elif state == 'str' and strings and len(strings[-1]) == 1:
        strings[-1].append(base_offset + n - 1)

    return ''.join(out), comments, [tuple(s) for s in strings if len(s) == 2]


def _scan_php_block(code: str, base_offset: int = 0):
    """PHP 代码块扫描：支持 //、/* */ 与 # 行注释。"""
    out = []
    comments = []
    strings = []
    i, n = 0, len(code)
    state = 'code'
    start = 0
    prefix_len = 2

    while i < n:
        c = code[i]
        nxt = code[i + 1] if i + 1 < n else ''
        if state == 'code':
            if c == '/' and nxt == '/':
                state, start, prefix_len = 'line', i, 2
                out.extend([' ', ' '])
                i += 2
                continue
            if c == '#' and nxt != '[':
                state, start, prefix_len = 'line', i, 1
                out.append(' ')
                i += 1
                continue
            if c == '/' and nxt == '*':
                state, start = 'block', i
                out.extend([' ', ' '])
                i += 2
                continue
            if c == '"' or c == "'":
                state, start = ('str' if c == '"' else 'char'), i
                strings.append([base_offset + i])
                out.append(' ')
                i += 1
                continue
            out.append(c)
            i += 1
            continue

        if state == 'line':
            if c == '\n':
                comments.append((base_offset + start, base_offset + i, code[start + prefix_len:i].strip(), 'line'))
                out.append('\n')
                state = 'code'
            else:
                out.append(' ')
            i += 1
            continue

        if state == 'block':
            if c == '*' and nxt == '/':
                comments.append((base_offset + start, base_offset + i + 2, code[start + 2:i].strip(), 'block'))
                out.extend([' ', ' '])
                state = 'code'
                i += 2
                continue
            out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

        if state in ('str', 'char'):
            term = '"' if state == 'str' else "'"
            if c == '\\' and i + 1 < n:
                out.append(' ')
                out.append('\n' if nxt == '\n' else ' ')
                i += 2
                continue
            if c == term:
                strings[-1].append(base_offset + i)
                out.append(' ')
                state = 'code'
            else:
                out.append('\n' if c == '\n' else ' ')
            i += 1
            continue

    if state == 'line':
        comments.append((base_offset + start, base_offset + n, code[start + prefix_len:n].strip(), 'line'))
    elif state == 'block':
        comments.append((base_offset + start, base_offset + n, code[start + 2:n].strip(), 'block'))
    elif state in ('str', 'char') and strings and len(strings[-1]) == 1:
        strings[-1].append(base_offset + n - 1)

    return ''.join(out), comments, [tuple(s) for s in strings if len(s) == 2]


_WEB_SUBBLOCK_RE = re.compile(
    r'(?is)(<style\b[^>]*>)([\s\S]*?)(</style>)'
    r'|(<script\b([^>]*)>)([\s\S]*?)(</script>)'
    r'|(<\?(?:php|=)?)([\s\S]*?)(\?>|$)'
)


def _scan_web(code: str, is_php: bool = False):
    """HTML / Vue / Svelte / XML / SVG / PHP 多上下文扫描器。

    - 标签正文区：仅识别 <!-- ... --> 注释，不误伤正文引号、斜杠或 URL
    - <style> 区：走 CSS 扫描器（支持 /* */，保护 url(...)）
    - <script> 区：走 JS 扫描器（支持 //、/* */、模板字符串）
    - <?php ... ?> 区：走 PHP 扫描器（支持 //、/* */、#）
    """
    out_parts = []
    comments = []
    strings = []
    script_ranges = []

    def _scan_markup_chunk(chunk: str, offset: int):
        buf = list(chunk)
        for m in re.finditer(r'<!--([\s\S]*?)-->', chunk):
            s, e = m.start(), m.end()
            comments.append((offset + s, offset + e, m.group(1).strip(), 'html'))
            for k in range(s, e):
                if buf[k] != '\n':
                    buf[k] = ' '
        out_parts.append(''.join(buf))

    pos = 0
    for m in _WEB_SUBBLOCK_RE.finditer(code):
        if m.start() > pos:
            _scan_markup_chunk(code[pos:m.start()], pos)
        if m.group(1) is not None:
            open_tag, body, close_tag = m.group(1), m.group(2), m.group(3)
            allow_sl = bool(re.search(r"lang\s*=\s*['\"](?:scss|sass|less|stylus)['\"]", open_tag, re.I))
            body_off = m.start(2)
            masked_b, coms_b, strs_b = _scan_css(body, allow_line_comment=allow_sl, base_offset=body_off)
            out_parts.append(open_tag + masked_b + close_tag)
            comments.extend(coms_b)
            strings.extend(strs_b)
        elif m.group(4) is not None:
            open_tag, attrs, body, close_tag = (m.group(4), m.group(5) or '', m.group(6), m.group(7))
            non_js = bool(
                re.search(
                    r"type\s*=\s*['\"](?:application/(?:ld\+)?json|text/(?:template|html|plain|x-template))['\"]",
                    attrs,
                    re.I,
                )
            )
            if non_js:
                out_parts.append(m.group(0))
            else:
                body_off = m.start(6)
                masked_b, coms_b, strs_b = _scan_c_like(body, sublang='js', base_offset=body_off)
                out_parts.append(open_tag + masked_b + close_tag)
                comments.extend(coms_b)
                strings.extend(strs_b)
                script_ranges.append((body_off, body_off + len(body)))
        else:
            open_tag, body, close_tag = m.group(8), m.group(9), m.group(10)
            if is_php or open_tag.lower().startswith('<?php') or open_tag == '<?=':
                body_off = m.start(9)
                masked_b, coms_b, strs_b = _scan_php_block(body, base_offset=body_off)
                out_parts.append(open_tag + masked_b + close_tag)
                comments.extend(coms_b)
                strings.extend(strs_b)
            else:
                out_parts.append(m.group(0))
        pos = m.end()

    if pos < len(code):
        _scan_markup_chunk(code[pos:], pos)

    comments.sort(key=lambda x: x[0])
    return ''.join(out_parts), comments, strings, script_ranges


def _scan_dispatch(code: str, family: str, sublang: str):
    """统一词法扫描入口，返回 (masked, comments, strings, script_ranges)。"""
    if family == 'html':
        return _scan_web(code, is_php=False)
    if family == 'php':
        return _scan_web(code, is_php=True)
    if family == 'css':
        allow_sl = sublang in ('scss', 'less', 'styl')
        m, c, s = _scan_css(code, allow_line_comment=allow_sl)
        return m, c, s, []
    if family == 'python':
        m, c, s = _scan_python(code)
        return m, c, s, []
    if family == 'shell':
        m, c, s = _scan_shell(code, sublang=sublang)
        return m, c, s, []
    if family == 'sql':
        m, c, s = _scan_sql_dash(code, sublang=sublang)
        return m, c, s, []
    if family == 'matlab':
        m, c, s = _scan_percent(code, sublang=sublang)
        return m, c, s, []
    if family == 'batch':
        m, c, s = _scan_batch(code)
        return m, c, s, []
    if family == 'vb':
        m, c, s = _scan_vb(code)
        return m, c, s, []
    if family == 'lisp':
        m, c, s = _scan_lisp_semi(code)
        return m, c, s, []
    m, c, s = _scan_c_like(code, sublang=sublang)
    return m, c, s, []


_ID = re.compile(r'[A-Za-z_]\w*')


def _strip_templates(s: str) -> str:
    while '<' in s:
        s2 = re.sub(r'<[^<>{}]*>', '', s)
        if s2 == s:
            break
        s = s2
    return s


def _is_camel(name: str) -> bool:
    return bool(re.search(r'[a-z][A-Z]', name))


def _words(name: str):
    if '_' in name:
        return [p for p in name.split('_') if p]
    return re.findall(r'[A-Z]+(?=[A-Z][a-z]|[0-9]|$)|[A-Z]?[a-z]+|[0-9]+', name)


def _blank_spans(s: str, spans) -> str:
    out = list(s)
    for a, b in spans:
        for k in range(a, min(b, len(s))):
            if out[k] != '\n':
                out[k] = ' '
    return ''.join(out)


_FN = re.compile(
    r'(?m)^[ \t]*[^\n;{}]*?[ \t:*&]([A-Za-z_]\w*)\s*\(([^;{}]*)\)\s*'
    r'(?:const\s*)?(?:noexcept\s*)?(?:override\s*)?(?:final\s*)?'
    r'(?:->\s*[^;{]*?)?\s*\{'
)
_DECL = re.compile(r'(?<![\w.>])([A-Za-z_]\w*)\s+[&*]*\s*([A-Za-z_]\w*)\s*(?==|;|,|\)|\]|\[)')
_P = re.compile(
    r'(?:^|,|\()\s*(?:const\s+)?([A-Za-z_][\w:]*(?:<[^<>]*>)?)\s+[&*]*\s*([A-Za-z_]\w*)\s*(?=,|\)|$)',
    re.M,
)
_USE = re.compile(r'(?:\.|->|::)\s*([A-Za-z_]\w*)')


def _function_spans(masked: str):
    """找出所有 C 系大括号函数定义：返回 (start, end, name, header, body_start, body_end)。"""
    spans = []
    for m in _FN.finditer(masked):
        name = m.group(1)
        if name in _KEYWORDS or name in ('std', 'const', 'return'):
            continue
        body_start = m.end() - 1
        depth, i = 0, body_start
        n = len(masked)
        while i < n:
            ch = masked[i]
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    spans.append((m.start(), i + 1, name, m.group(2), body_start, i))
                    break
            i += 1
    return spans


def _is_type_like(token: str) -> bool:
    """只把真正的类型名/类型关键字当作声明前缀，不把 return/delete/throw 当类型。"""
    if not token:
        return False
    return (
        token in _TYPE_KEYWORDS
        or token.startswith('std::')
        or token.endswith('_t')
        or token[0].isupper()
        or token in _STD_TYPES
    )


def _shorten(name: str, used, rng) -> str | None:
    parts = _words(name)
    out_parts = []
    for p in parts:
        pl = p.lower()
        out_parts.append(ABBR.get(pl, p[:3] if len(p) > 3 else p))
    if '_' in name:
        s = '_'.join(out_parts)
    else:
        s = ''.join(out_parts)
    if not s or s == name or len(s) < 3:
        return None
    if s[0].isdigit():
        s = '_' + s
    forbidden = used | _KEYWORDS | _STD_TYPES | _RENAME_RESERVED
    if s in forbidden:
        k = 2
        while s + str(k) in forbidden:
            k += 1
        s = s + str(k)
    if len(s) >= len(name):
        return None
    return s


def _next_code_line(code_lines: list[str], end_line: int) -> str:
    """从注释结束行的下一行起，找紧邻的非空代码行（最多向下看 2 行）。"""
    for offset in (1, 2):
        idx = end_line + offset
        if idx < len(code_lines) and code_lines[idx].strip():
            return code_lines[idx]
    return ''


def _is_duplicate_comment(t: str, next_line: str) -> bool:
    """注释是否在复读下一行代码：注释词是代码标识符的子串。"""
    words = [w for w in re.findall(r'[A-Za-z_]\w*', t.lower()) if len(w) >= 4]
    toks = re.findall(r'[A-Za-z_]\w*', next_line.lower())
    if not words or not toks:
        return False
    hit = sum(1 for w in words if any(w in tk for tk in toks))
    return hit / len(words) >= 0.3


def _is_protected_comment(t: str, start: int, code: str) -> bool:
    if start == 0 and code.startswith('#!'):
        return True
    if _PROTECTED_COMMENT_RE.search(t):
        return True
    return False


def _is_banner_comment(t: str, kind: str) -> bool:
    """判断是否是 AI 标志性的装饰分节横幅注释（===== 顶栏 ===== / ----- xxx -----）。"""
    if not t:
        return False
    if kind == 'block' and t.lstrip().startswith('*') and '\n' in t:
        body_lines = [ln.strip(' *\t') for ln in t.splitlines()]
        return any(bool(_AI_BANNER_RE.search(ln)) for ln in body_lines if ln)
    return bool(_AI_BANNER_RE.search(t))


_PAD = '\ue000'
_DEL_LINE = '\ue001'


def _pad(name: str, short: str) -> str:
    return short + _PAD * max(0, len(name) - len(short))


def _final_cleanup(text: str) -> str:
    text = text.replace(_PAD, '')
    raw_lines = text.split('\n')
    out, blank_run = [], 0
    for ln in raw_lines:
        if _DEL_LINE in ln and ln.replace(_DEL_LINE, '').strip() == '':
            continue
        ln = ln.replace(_DEL_LINE, '').rstrip()
        if ln.strip() == '':
            blank_run += 1
            if blank_run > 2:
                continue
        else:
            blank_run = 0
        out.append(ln)
    while out and out[0] == '':
        out.pop(0)
    return '\n'.join(out)


def _strip_ai_utm(text: str) -> tuple[str, int]:
    """清理 URL 中的 AI 来源追踪参数（utm_source=chatgpt.com 等），保持 URL 语法完好。"""
    cnt = 0

    def _repl(m: re.Match) -> str:
        nonlocal cnt
        cnt += 1
        lead = m.group(1)
        matched = m.group(0)
        if matched.endswith('&'):
            return lead
        return ''

    out = _AI_UTM_PARAM_RE.sub(_repl, text)
    return out, cnt


def _detect_web_traces(compact_code: str, family: str) -> list[str]:
    """探测网页/样式/脚本中的 AI 平台域名、追踪参数、generator meta、平台溯源属性。"""
    hits = []
    low = compact_code.lower()
    for dom in _AI_PLATFORM_DOMAINS:
        if dom in low:
            hits.append(f'平台域名:{dom}')
    if _AI_UTM_PARAM_RE.search(compact_code):
        hits.append('AI追踪参数(utm_source)')
    if family in ('html', 'php'):
        for m in _AI_META_GENERATOR_RE.finditer(compact_code):
            tag_low = m.group(0).lower()
            if any(k in tag_low for k in _AI_META_KEYWORDS):
                hits.append('meta:generator')
                break
        if _AI_DATA_ATTR_RE.search(compact_code):
            hits.append('平台data-*溯源属性')
    return hits


def _clean_web_traces(compact_code: str, family: str) -> tuple[str, list[str]]:
    """安全清理网页/样式/脚本中的 AI 平台域名、追踪参数、generator meta 与溯源属性。"""
    actions = []
    text = compact_code
    for pat, repl, desc in _WEB_URL_REWRITES:
        text, cnt = pat.subn(repl, text)
        if cnt:
            actions.append(f'{desc} ×{cnt}')
    text, utm_cnt = _strip_ai_utm(text)
    if utm_cnt:
        actions.append(f'清除 AI 追踪参数 ×{utm_cnt}')
    if family in ('html', 'php'):
        removed_meta = 0

        def _drop_meta(m: re.Match) -> str:
            nonlocal removed_meta
            tag_low = m.group(0).lower()
            if any(k in tag_low for k in _AI_META_KEYWORDS):
                removed_meta += 1
                return ''
            return m.group(0)

        text = _AI_META_GENERATOR_RE.sub(_drop_meta, text)
        if removed_meta:
            actions.append(f'删除 AI generator meta ×{removed_meta}')
        text, attr_cnt = _AI_DATA_ATTR_RE.subn('', text)
        if attr_cnt:
            actions.append(f'清除平台 data-* 溯源属性 ×{attr_cnt}')
    return text, actions


def _norm(x, lo, hi):
    if hi <= lo:
        return 0.5
    return max(0.0, min(1.0, (x - lo) / (hi - lo)))


def _band(score: float) -> str:
    if score < 25:
        return '低（接近手写）'
    if score < 45:
        return '偏低'
    if score < 65:
        return '中等'
    if score < 82:
        return '高（像 AI 直出）'
    return '很高（AI 直出特征明显）'


def analyze(code: str, lang: str = 'auto') -> dict:
    code = code.lstrip('\ufeff')
    compact, uri_items = _extract_data_uris(code)
    family, sublang = detect_lang(compact, lang)
    masked, comments, _strings, _scripts = _scan_dispatch(compact, family, sublang)
    lines = max(1, compact.count('\n') + 1)
    n_com = len(comments)
    com_density = n_com / lines

    docs = 0
    banners = 0
    for s, e, t, kind in comments:
        if kind == 'block' and t.lstrip().startswith('*'):
            docs += 1
        elif kind == 'line' and family == 'c-like' and t.startswith('/'):
            docs += 1
        if _is_banner_comment(t, kind):
            banners += 1
    doc_ratio = docs / max(1, n_com)
    banner_ratio = banners / max(1, n_com)

    code_lines = masked.split('\n')
    dup = 0
    for s, e, t, kind in comments:
        if not t:
            continue
        ln = masked.count('\n', 0, e)
        nxt = _next_code_line(code_lines, ln)
        if _is_duplicate_comment(t, nxt):
            dup += 1
    dup_ratio = dup / max(1, n_com)

    ids = [w for w in _ID.findall(masked) if w not in _KEYWORDS and len(w) >= 3]
    if ids:
        avg_len = sum(len(w) for w in ids) / len(ids)
        var = sum((len(w) - avg_len) ** 2 for w in ids) / len(ids)
        sd_len = var ** 0.5
    else:
        avg_len, sd_len = 0.0, 0.0

    multi = [w for w in ids if '_' in w or _is_camel(w)]
    snake = sum(1 for w in multi if '_' in w)
    style_uni = max(snake, len(multi) - snake) / len(multi) if multi else 0.5

    brace_end = len(re.findall(r'(?m)^[ \t]*[^{\s][^\n]*\{[ \t]*$', masked))
    brace_own = len(re.findall(r'(?m)^[ \t]*\{[ \t]*$', masked))
    total_brace = brace_end + brace_own
    brace_uni = max(brace_end, brace_own) / total_brace if total_brace else 0.5

    low = compact.lower()
    mk_hits = [x for x in _MARKERS if _marker_in_text(x, low)]
    web_traces = _detect_web_traces(compact, family)
    emb_info = (
        _inspect_embedded_images(uri_items)
        if uri_items
        else {'total': 0, 'with_meta': 0, 'with_ai': 0, 'segments': []}
    )
    mk = len(mk_hits) + len(web_traces) + (1 if emb_info['with_ai'] else 0)

    s1 = _norm(com_density, 0.03, 0.28)
    s2 = max(_norm(doc_ratio, 0.08, 0.55), _norm(banner_ratio, 0.12, 0.65))
    s3 = _norm(dup_ratio, 0.05, 0.35)
    s4 = 0.5 * _norm(avg_len, 6.0, 11.0) + 0.5 * (1 - _norm(sd_len, 1.6, 4.6))
    s5 = _norm(style_uni, 0.55, 1.0)
    s6 = _norm(brace_uni, 0.72, 1.0)
    s7 = 1.0 if mk else (0.35 if emb_info['with_meta'] else 0.0)

    parts = {'s1': s1, 's2': s2, 's3': s3, 's4': s4, 's5': s5, 's6': s6, 's7': s7}
    weights = {
        's1': 0.2,
        's2': 0.15,
        's3': 0.15,
        's4': 0.2,
        's5': 0.1,
        's6': 0.1,
        's7': 0.1,
    }
    score = sum(parts[k] * w for k, w in weights.items()) * 100

    return {
        'score': round(score, 1),
        'band': _band(score),
        'lang': family,
        'sublang': sublang,
        'lang_label': LANG_LABELS.get(family, family),
        'lines': lines,
        'comments': n_com,
        'banners': banners,
        'comment_density': round(com_density, 3),
        'doc_ratio': round(doc_ratio, 3),
        'banner_ratio': round(banner_ratio, 3),
        'duplicate_ratio': round(dup_ratio, 3),
        'identifiers': len(ids),
        'avg_ident_len': round(avg_len, 1),
        'ident_len_sd': round(sd_len, 2),
        'style_uniformity': round(style_uni, 3),
        'brace_uniformity': round(brace_uni, 3),
        'ai_markers': mk,
        'web_traces': web_traces,
        'embedded_images': emb_info,
        'components': {k: round(v, 3) for k, v in parts.items()},
    }


def report(before: dict, after: dict | None = None) -> str:
    out = []
    a = before
    out.append(f"代码 AI 痕迹评测（{a.get('lang_label', a['lang'])}）")
    out.append('==============================================')
    out.append('  行数            %d' % a['lines'])
    out.append('  注释数          %d（含分节横幅 %d）' % (a['comments'], a.get('banners', 0)))
    out.append('  注释密度        %.3f' % a['comment_density'])
    out.append('  文档/横幅占比   %.3f / %.3f' % (a['doc_ratio'], a.get('banner_ratio', 0.0)))
    out.append('  复读注释占比    %.3f' % a['duplicate_ratio'])
    out.append('  标识符均长      %.1f' % a['avg_ident_len'])
    out.append('  标识符长度 SD   %.2f   ← 越低越像 AI' % a['ident_len_sd'])
    out.append('  命名风格统一度  %.3f   ← 越高越像 AI' % a['style_uniformity'])
    out.append('  括号风格统一度  %.3f   ← 越高越像 AI' % a['brace_uniformity'])
    out.append('  AI/平台指纹     %d 处' % a['ai_markers'])
    if a.get('web_traces'):
        out.append('  网页平台特征    %s' % ', '.join(a['web_traces']))
    emb = a.get('embedded_images') or {}
    if emb.get('total'):
        out.append('  内嵌 Base64 图  %d 张（含元数据 %d 张）' % (emb['total'], emb.get('with_meta', 0)))
    out.append('----------------------------------------------')
    out.append('  AI 痕迹分       %s   判定：%s' % (a['score'], a['band']))
    if after:
        d = after['score'] - before['score']
        arrow = '↓' if d < 0 else ('↑' if d > 0 else '=')
        out.append('')
        out.append('处理后')
        out.append('==============================================')
        out.append('  注释密度        %.3f（横幅 %d）' % (after['comment_density'], after.get('banners', 0)))
        out.append('  文档/横幅占比   %.3f / %.3f' % (after['doc_ratio'], after.get('banner_ratio', 0.0)))
        out.append('  复读注释占比    %.3f' % after['duplicate_ratio'])
        out.append('  标识符均长      %.1f' % after['avg_ident_len'])
        out.append('  标识符长度 SD   %.2f' % after['ident_len_sd'])
        out.append('  AI/平台指纹     %d 处' % after['ai_markers'])
        out.append('----------------------------------------------')
        out.append('  AI 痕迹分       %s   判定：%s' % (after['score'], after['band']))
        out.append('  变化            %s %.1f 分' % (arrow, abs(d)))
    return '\n'.join(out)


def deai_code(
    code: str,
    lang: str = 'auto',
    strength: int = 2,
    seed: int = 42,
    rename: bool = True,
    scrub_images: bool = True,
) -> dict:
    code = code.lstrip('\ufeff')
    rng = random.Random(seed)
    before = analyze(code, lang)

    compact, uri_items = _extract_data_uris(code)
    family, sublang = detect_lang(compact, lang)

    web_fixes = []
    if family in ('html', 'css', 'php', 'c-like'):
        compact, web_fixes = _clean_web_traces(compact, family)

    masked, comments, strings, script_ranges = _scan_dispatch(compact, family, sublang)

    removed = []
    removed_set = set()
    spans = _function_spans(masked) if family == 'c-like' else []

    for s, e, t, kind in comments:
        if _is_protected_comment(t, s, compact):
            continue
        low = t.lower()
        if any(_marker_in_text(mk, low) for mk in _MARKERS):
            removed.append((s, e, 'ai-marker'))
            removed_set.add((s, e))

    if strength >= 1:
        code_lines = masked.split('\n')
        for s, e, t, kind in comments:
            if (s, e) in removed_set or not t or _is_protected_comment(t, s, compact):
                continue
            if _is_banner_comment(t, kind):
                removed.append((s, e, 'ai-banner'))
                removed_set.add((s, e))
                continue
            ln = masked.count('\n', 0, e)
            nxt = _next_code_line(code_lines, ln)
            if _is_duplicate_comment(t, nxt):
                removed.append((s, e, 'duplicate'))
                removed_set.add((s, e))

    if strength >= 2:
        for s, e, t, kind in comments:
            if (s, e) in removed_set or not t or _is_protected_comment(t, s, compact):
                continue
            low = t.lower().strip('/*!#-% \t')
            if any(re.search(rx, low) for rx in _AI_COMMENT_RE):
                removed.append((s, e, 'verbose-template'))
                removed_set.add((s, e))
                continue
            is_doc = (
                (kind == 'block' and t.lstrip().startswith('*'))
                or (kind == 'line' and family == 'c-like' and t.startswith('/'))
            )
            if is_doc and spans:
                for fs, fe, _n, _h, bs, be in spans:
                    if fs >= e and not masked[e:fs].strip():
                        if masked.count('\n', bs, be) <= 2:
                            removed.append((s, e, 'doc-on-trivial'))
                            removed_set.add((s, e))
                        break

    if strength >= 3:
        for s, e, t, kind in comments:
            if (s, e) in removed_set or not t or _is_protected_comment(t, s, compact):
                continue
            if (
                '\n' not in t
                and len(t) <= 28
                and not re.search(r'(?i)\b(?:todo|fixme|hack|bug|xxx|warn)\b', t)
            ):
                removed.append((s, e, 'short-label'))
                removed_set.add((s, e))

    renames = {}
    renamed_hits = 0
    rename_diffs = {}
    if rename and strength >= 1 and family == 'c-like':
        preproc_spans = [(m.start(), m.end()) for m in re.finditer(r'(?m)^[ \t]*#.*$', masked)]
        memberish = set(_USE.findall(masked))
        type_names = set(re.findall(r'\b[A-Z]\w*\b', masked)) | _STD_TYPES
        rate = {1: 0.15, 2: 0.4, 3: 0.7}.get(strength, 0.35)
        base_work = _blank_spans(masked, preproc_spans)
        work = base_work
        for fs, fe, _n, header, bs, be in reversed(spans):
            span_text = work[fs:fe]
            stripped = _strip_templates(span_text)
            cands = set()
            for m in _DECL.finditer(stripped):
                g1, g2 = m.group(1), m.group(2)
                if g1 == g2 or not _is_type_like(g1):
                    continue
                cands.add(g2)
            for m in _P.finditer(_strip_templates(header)):
                g1, g2 = m.group(1), m.group(2)
                if g1 == g2 or not _is_type_like(g1):
                    continue
                cands.add(g2)
            used = set(_ID.findall(span_text))
            for c in sorted(cands, key=len, reverse=True):
                if len(c) < 10 or c in _KEYWORDS or c[0].isupper():
                    continue
                if c in type_names or c in memberish or c in _STD_TYPES:
                    continue
                if c in renames:
                    short = renames[c]
                    if short in (used | _KEYWORDS | _STD_TYPES | _RENAME_RESERVED) or len(short) >= len(c):
                        continue
                else:
                    if rng.random() > rate:
                        continue
                    short = _shorten(c, used, rng)
                    if not short:
                        continue
                    renames[c] = short
                span_text = re.sub(
                    r'(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])' % re.escape(c),
                    lambda m: _pad(c, short),
                    span_text,
                )
                renamed_hits += 1
                used.add(short)
            work = work[:fs] + span_text + work[fe:]
        for idx, (ch_old, ch_new) in enumerate(zip(base_work, work)):
            if ch_old != ch_new:
                rename_diffs[idx] = ch_new

    out = list(compact)
    for idx, ch_new in rename_diffs.items():
        out[idx] = ch_new

    for s, e, t, kind in comments:
        if (s, e) not in removed_set:
            continue
        line_start = compact.rfind('\n', 0, s) + 1
        line_end = compact.find('\n', e)
        if line_end == -1:
            line_end = len(compact)
        whole_line = compact[line_start:s].strip() == '' and compact[e:line_end].strip() == ''
        fill = _DEL_LINE if whole_line else ' '
        for k in range(s, min(e, len(out))):
            if out[k] != '\n':
                out[k] = fill

    text_compact = _final_cleanup(''.join(out))

    embedded_summary = {
        'total': len(uri_items),
        'cleaned': 0,
        'bytes_saved': 0,
        'segments': [],
    }
    if uri_items:
        if scrub_images:
            repl_map, embedded_summary = _scrub_embedded_images(uri_items)
        else:
            repl_map = {it['token']: it['raw_match'] for it in uri_items}
        text = _restore_data_uris(text_compact, repl_map)
    else:
        text = text_compact

    after = analyze(text, lang)
    return {
        'text': text,
        'before': before,
        'after': after,
        'removed_comments': removed,
        'renames': renames,
        'renamed_hits': renamed_hits,
        'web_fixes': web_fixes,
        'embedded_images': embedded_summary,
    }
