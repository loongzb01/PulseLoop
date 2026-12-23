"""秘密脱敏：按 JSON 的解码语义认秘密（2026-10-29 R3 复审）。

标准 JSON 解码字符串就是"按规则解一层反斜杠转义"；字符串里再嵌 JSON 时每层的转义各自独立，转义用的反斜杠本身
在外层也可以写成 \\u005c（"\\u005cu003c" 解两次得 "<"）。所以不按写法枚举（混合转义的组合随层数爆炸），而是按解码认：

1. 视图：第 k 层视图 = 原文按 JSON 字符串规则解 k 次转义（不合法的反斜杠原样留下，代理对合成一个字符）。
   标准 JSON 解码 k 层能还原的秘密，一定原样出现在第 k 层视图里；JSON 的结构字符不含转义，整行一起解不影响字符串内容。
   scan 的结果分三种：命中；解到再没有可解的转义仍没命中（有定论：确认没有）；到层数上限还有可解的转义（没有定论）。
   只有"有定论且没命中"才放行原文（R3 复审第二轮：以前把"8 层内没看到"当成确认没有，9 层的合法嵌套 JSON 因此连
   结构解码都没做就原样输出）。没有反斜杠的文本只看原文一层就有定论。
2. 结构：快速扫描（QUICK_VIEWS 层）没定论或命中、且像 JSON 的行，整行解析成 JSON 后按结构脱敏，逐个字符串递归同样处理；
   字符串本身是 JSON 文档的直接接着按结构拆、不先扫视图，所以合法嵌套 JSON 的层数只受 MAX_DEPTH 限制，不受视图层数限制。
   改过才重新序列化（尽量沿用原来的分隔符与 ASCII 写法），逐串确认过没改的原样保留字节。逐串确认之后原文里还可能命中的
   只有字符串外的（数字之类，原样出现）和含引号、横跨字符串边界的秘密，各补一次检查，命中就按原文定位。
3. 兜底：解析不了的（普通文本、半截行、结构递归超限的），完整扫描 MAX_VIEWS 层视图：命中就按视图定位——解码时记下每个
   字符来自原文哪一段，把原文对应的整段换成摘要，换完再验；仍然命中、或到上限仍没有定论的，这一段整段换成带摘要的
   省略说明，不原样输出。
4. 跨行：只有含换行的秘密会跨行。先在全文的视图里整段认、换成它自己的摘要；按换行切开的每段（≥8 字符）再当秘密逐行认，整段没认到的也不漏。

有界：视图 MAX_VIEWS 层；结构递归（容器层数 + 字符串里嵌 JSON 的层数）MAX_DEPTH 层，超出的行交回兜底；
超长的单行按 WINDOW 分窗定位（窗口互相重叠 OVERLAP，起点挪到前 12 个字符没有反斜杠的位置，转义不会被切开），
分窗漏掉的由整行复验兜住（那一行换成省略说明）。
"""
from __future__ import annotations

import json
import re
from array import array
from functools import lru_cache

from pulseloop.kernel.events import digest

MAX_VIEWS = 8           # 解析不了的文本最多认到解 8 层转义；每深一层合法 JSON 重新算
MAX_DEPTH = 256         # 结构递归（容器层数 + 字符串里嵌 JSON 的层数）上限
WINDOW = 1 << 20        # 定位写法时单个窗口的字符数
OVERLAP = 1 << 16       # 窗口重叠；单个秘密在原文里的写法超过 OVERLAP/2 可能被窗口切开，由整行复验兜住
MAX_PASSES = 3          # 定位替换后复验的轮数
QUICK_VIEWS = 2         # 进结构解析前的快速否定只看 2 层：解到再没有可解的转义才算确认没有，否则交给结构或兜底

_ESCAPE = re.compile(r'\\u([dD][89abAB][0-9a-fA-F]{2})\\u([dD][c-fC-F][0-9a-fA-F]{2})'
                     r'|\\u([0-9a-fA-F]{4})|\\(["\\/bfnrt])')
_SHORT = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_SURROGATE = re.compile("[\ud800-\udfff]")
_JSON_START = re.compile(r'\s*[{\["]')   # 像 JSON 文档的开头（对象、数组、字符串字面量）；不复制字符串
_NUMBER_CHARS = re.compile(r"[-+0-9.eEINafinty]+")   # 能出现在 JSON 数字写法（含 NaN/Infinity）里的字符
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NOTHING = object()


def _number_text(value) -> str:
    """数字落进事件日志与产物时的写法（json.dumps 的写法：整数照写，浮点数用 float.__repr__）。"""
    return int.__repr__(value) if isinstance(value, int) else json.dumps(value)


def _child(path: str, key) -> str:
    if isinstance(key, int):
        return f"{path}[{key}]"
    return f"{path}.{key}" if _IDENTIFIER.fullmatch(key) else f"{path}[{json.dumps(key, ensure_ascii=False)}]"


def _char(match) -> str:
    if match.group(1):
        high, low = int(match.group(1), 16), int(match.group(2), 16)
        return chr(0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00))
    if match.group(3):
        return chr(int(match.group(3), 16))
    return _SHORT[match.group(4)]


def _unescape_mapped(text: str):
    """解一层转义并记下映射：starts[i] 是结果第 i 个字符在 text 里的起点，starts[-1] = len(text)。"""
    out, starts, pos = [], array("q"), 0
    for match in _ESCAPE.finditer(text):
        begin = match.start()
        if begin > pos:
            out.append(text[pos:begin])
            starts.extend(range(pos, begin))
        out.append(_char(match))
        starts.append(begin)
        pos = match.end()
    if not starts and pos == 0:
        return None, None
    out.append(text[pos:])
    starts.extend(range(pos, len(text) + 1))
    return "".join(out), starts


def _safe_start(text: str, start: int) -> int:
    """窗口起点往后挪到前 12 个字符里没有反斜杠的位置（转义序列最长 12 个字符，挪到这里任何一层都不会切开转义）。"""
    for pos in range(start, min(start + OVERLAP // 2, len(text))):
        if text.rfind("\\", max(0, pos - 12), pos) == -1:
            return pos
    return start


def _dumps(value, original_value, original_text: str, canonical: bool = False) -> str:
    """安全序列化：沿用原行的分隔符与 ASCII 写法（能对上就用），否则标准写法；含孤立代理项时一律转义成 ASCII。"""
    style = {"separators": (", ", ": "), "ensure_ascii": False}
    for separators in () if canonical else ((", ", ": "), (",", ":")):
        for ascii_only in (False, True):
            if json.dumps(original_value, separators=separators, ensure_ascii=ascii_only) == original_text:
                style = {"separators": separators, "ensure_ascii": ascii_only}
                break
        else:
            continue
        break
    text = json.dumps(value, **style)
    if not style["ensure_ascii"] and _SURROGATE.search(text):
        text = json.dumps(value, separators=style["separators"])
    return text


class _TooDeep(Exception):
    pass


def _omitted(text: str, why: str) -> str:
    return f"[脱敏：{why}，已省略 {len(text)} 字符：{digest(text)}]"


class Redactor:
    def __init__(self, secrets: tuple[str, ...]):
        # 含换行的秘密会跨行：按换行切开的每段（≥8 字符，与短值不脱敏同口径）也当秘密逐行认
        pieces = {piece for secret in secrets if "\n" in secret for piece in secret.split("\n") if len(piece) >= 8}
        self.secrets = tuple(sorted(set(secrets) | pieces, key=lambda s: (-len(s), s)))   # 长的在前
        self.multiline = tuple(secret for secret in secrets if "\n" in secret)
        self.quoted = tuple(secret for secret in self.secrets if '"' in secret)   # 只有含引号的才可能横跨字符串边界
        # 只有全由数字写法字符组成的秘密才可能出现在数字里；没有这样的秘密，数字一律不看
        self.numeric = tuple(secret for secret in self.secrets if _NUMBER_CHARS.fullmatch(secret))
        self.digests = {secret: digest(secret) for secret in self.secrets}

    def scan(self, text: str, secrets=None, levels: int = MAX_VIEWS) -> tuple[bool, bool]:
        """(命中, 有定论)。逐层解转义：任一层视图出现秘密即命中；解到再没有可解的转义仍没命中即有定论（确认没有）；
        解到 levels 层还有可解的转义即没有定论——没有定论不等于没有。"""
        secrets = self.secrets if secrets is None else secrets
        view = text
        for level in range(levels + 1):
            if any(secret in view for secret in secrets):
                return True, True
            if "\\" not in view:
                return False, True
            if level == levels:
                return False, _ESCAPE.search(view) is None
            view, count = _ESCAPE.subn(_char, view)
            if not count:
                return False, True
        return False, False

    def number_secret(self, value):
        """数字的写法里含哪个秘密（按 json.dumps 的写法做子串精确匹配，不按数值近似）；不含返回 None。"""
        if not self.numeric or isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        text = _number_text(value)
        return next((secret for secret in self.numeric if secret in text), None)

    # ---- 结构值：dict/list/str（事件、结果、progress）

    def value(self, value, nest: int = 0, depth: int = 0, *, numbers: bool = True, path: str = "$", changes=None):
        """结构值逐项脱敏。numbers：数字的写法（json.dumps 的写法，即落进日志与产物的样子）里含秘密的，换成该秘密的摘要
        字符串——按写法的子串精确匹配，不按数值近似；JSON 里因此是带引号的字符串，仍可解析。changes 给了就记下被换掉的
        数字的位置（JSON 路径，键是脱敏后的），调用方据此提示并核对输出契约。"""
        if isinstance(value, str):
            return self._string(value, nest, depth)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            secret = self.number_secret(value) if numbers else None
            if secret is None:
                return value
            if changes is not None:
                changes.append(path)
            return self.digests[secret]
        if isinstance(value, (dict, list)) and depth >= MAX_DEPTH:
            if nest:
                raise _TooDeep()   # 在某一行的结构脱敏里：交回那一行兜底
            return f"[脱敏：嵌套超过 {MAX_DEPTH} 层，已省略]"
        track = changes is not None   # 只有要记位置时才拼路径
        if isinstance(value, dict):
            out = {}
            for k, v in value.items():
                key = self._string(k, nest, depth + 1)
                out[key] = self.value(v, nest, depth + 1, numbers=numbers,
                                      path=_child(path, key) if track else path, changes=changes)
            return out
        if isinstance(value, list):
            return [self.value(v, nest, depth + 1, numbers=numbers, path=_child(path, i) if track else path, changes=changes)
                    for i, v in enumerate(value)]
        return value

    # ---- 文本：原始产物、字符串字段

    def text(self, text: str, nest: int = 0, depth: int = 0) -> str:
        if "\\" not in text and not any(secret in text for secret in self.secrets):
            return text   # 没有反斜杠就没有任何转义：原文里没有就哪一层都没有
        if "\n" not in text:
            return self._line(text, nest, depth) if text else text   # 单行：同一次快速扫描不做两遍
        hit, settled = self.scan(text, levels=QUICK_VIEWS)
        if not hit and settled:
            return text   # 有定论地确认没有
        if self.multiline and self.scan(text, self.multiline)[0]:
            text = self.locate(text, self.multiline)   # 跨行的整段秘密先整段换成它自己的摘要
        lines = text.split("\n")
        for i, line in enumerate(lines):
            if line:
                lines[i] = self._line(line, nest, depth)   # 各段（≥8 字符）在这里逐行认，整段没认到的也不漏
        return "\n".join(lines)

    def _string(self, text: str, nest: int, depth: int) -> str:
        """结构里的字符串：本身是 JSON 文档就直接按结构拆（不先扫视图，否则每深一层都要再扫 MAX_VIEWS 遍），否则按文本处理。"""
        if "\\" not in text and not any(secret in text for secret in self.secrets):
            return text
        out = self._structural(text, nest, depth)
        return self.text(text, nest, depth) if out is _NOTHING else out

    def _line(self, line: str, nest: int, depth: int) -> str:
        if not _JSON_START.match(line):
            return self._fallback(line)   # 不像 JSON：只做一遍完整的视图扫描
        hit, settled = self.scan(line, levels=QUICK_VIEWS)
        if not hit and settled:
            return line
        out = self._structural(line, nest, depth)
        return self._fallback(line) if out is _NOTHING else out

    def _structural(self, text: str, nest: int, depth: int):
        """整段能解析成 JSON 就按结构脱敏：逐个字符串递归确认或换掉，改过才重新序列化，没改原样返回；
        不像 JSON、解析不了、递归超限返回 _NOTHING，交回调用方兜底。逐串确认过之后原文里还可能命中的只有两种：
        秘密落在字符串外（数字之类，字符串外没有转义，原文里一定是原样），或秘密含引号、横跨字符串边界——各补一次检查。"""
        if depth >= MAX_DEPTH or not _JSON_START.match(text):
            return _NOTHING
        stripped = text.strip()
        try:
            value = json.loads(stripped)
        except (ValueError, RecursionError):
            return _NOTHING
        try:
            cleaned = self.value(value, nest + 1, depth + 1)
        except (_TooDeep, RecursionError):
            return _NOTHING
        lead, trail = text[:len(text) - len(text.lstrip())], text[len(text.rstrip()):]
        out = text if cleaned == value else lead + _dumps(cleaned, value, stripped) + trail   # 没改：原样保留字节
        hit = lambda candidate: (any(secret in candidate for secret in self.secrets)
                                 or bool(self.quoted and self.scan(candidate, self.quoted)[0]))
        if out is text and hit(out):
            # 原文写法里有、规范写法里没有（如 1234567890123456789012345.0 这类数字写法）：改用规范写法，仍是合法 JSON
            out = lead + _dumps(cleaned, value, stripped, canonical=True) + trail
        if hit(out):
            return self._fallback(out, structured=True)   # 含引号的秘密横跨字符串边界：只能按原文定位
        return out

    def _fallback(self, text: str, structured: bool = False) -> str:
        """按视图定位换摘要，换完复验；仍命中、或（不是逐串确认过的结构）到视图上限没有定论，整段换成省略说明。"""
        original = text
        for _ in range(MAX_PASSES):
            hit, settled = self.scan(text)
            if not hit:
                if settled or structured:
                    return text
                return _omitted(original, f"转义超过 {MAX_VIEWS} 层，无法确认不含秘密")
            text = self.locate(text)
        return _omitted(original, "无法定位秘密的写法")

    # ---- 兜底：按视图定位原文里的写法，整段换成摘要

    def locate(self, text: str, secrets=None) -> str:
        secrets = self.secrets if secrets is None else secrets
        if len(text) <= WINDOW + OVERLAP:
            found = self._find(text, 0, secrets)
        else:
            found, start = [], 0
            while start < len(text):
                begin = _safe_start(text, start) if start else 0
                found += self._find(text[begin:begin + WINDOW + OVERLAP], begin, secrets)
                start += WINDOW
        if not found:
            return text
        found.sort(key=lambda hit: (hit[0], -hit[1]))
        pieces, pos, last = [], 0, None
        for begin, end, secret in found:
            if last is not None and begin < last[1]:
                last[1] = max(last[1], end)   # 重叠的命中（同一处在几层视图里都看得到）合成一段
                continue
            if last is not None:
                pieces += [text[pos:last[0]], self.digests[last[2]]]
                pos = last[1]
            last = [begin, end, secret]
        pieces += [text[pos:last[0]], self.digests[last[2]], text[last[1]:]]
        return "".join(pieces)

    def _find(self, text: str, offset: int, secrets):
        found, view, origin = [], text, None   # origin[i]：视图第 i 个字符在 text 里的起点；None 即恒等
        for level in range(MAX_VIEWS + 1):
            for secret in secrets:
                at = view.find(secret)
                while at != -1:
                    begin, end = at, at + len(secret)
                    if origin is not None:
                        begin, end = origin[begin], origin[end]
                    found.append((offset + begin, offset + end, secret))
                    at = view.find(secret, at + 1)
            if level == MAX_VIEWS or "\\" not in view:
                break
            view, starts = _unescape_mapped(view)
            if view is None:
                break
            origin = starts if origin is None else array("q", (origin[i] for i in starts))
        return found


@lru_cache(maxsize=64)
def redactor(secrets: tuple[str, ...]) -> Redactor:
    return Redactor(secrets)
