"""半结构化错误文案清洗（中文长句 / 堆栈片段 / HTML 错误页）。

现场错误文案就三种形态（spec.md §7）。清洗层把三者统一成规范化文本供抽取与
词法归并使用，**只做规范化不做诊断**；规范化结果必须保留原文引用（片段 + 字符
起止偏移），保证依据卡能点回原始文案（R1 溯源性的文案级落点）。

- **HTML 错误页**：去标签取可见文本；保留脚本块存在性标记与异常类型标记
  （如 ``502 Bad Gateway`` / ``java.net.SocketTimeoutException`` / ``ORA-12154``），
  这些标记往往才是定位根因的关键字；
- **堆栈片段**：提取异常类型行、首个应用帧（非 JDK/容器帧）、SQL 错误码；
- **中文长句**：全角半角统一、空白折叠、噪声前缀剥离（【错误】、系统提示、
  Trace ID 等），被剥离的前缀保留偏移可回查；
- **编码兜底**：UTF-8 失败按 GB18030 再试，仍失败标「不可解析」并给稳定错误码
  （计入失败清单由调用方完成，本模块只标注）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

#: 文案形态。
FORM_HTML = "html"
FORM_STACK = "stack"
FORM_CHINESE = "chinese_long"
FORM_PLAIN = "plain"

#: 编码兜底顺序。
_ENCODINGS: Tuple[str, ...] = ("utf-8", "gb18030")

#: 异常类型标记（堆栈/HTML/长句里都可能出现）：Java 全限定异常名、ORA 码、HTTP 状态短语。
_EXCEPTION_MARK_RE = re.compile(
    r"(?P<exc>(?:[a-z][a-z0-9_]*\.){2,}[A-Z][A-Za-z0-9_]*(?:Exception|Error|Timeout))"
    r"|(?P<ora>ORA-\d{4,5})"
    r"|(?P<http>\d{3}\s+(?:Bad Gateway|Gateway Time-out|Not Found|Internal Server Error|Service Unavailable))",
    re.IGNORECASE,
)

#: SQL 错误码（堆栈与长句里常见）。
_SQL_CODE_RE = re.compile(r"\b(ORA-\d{4,5}|SQLSTATE\[\w+\]|MySQL\s+\w+|errno\s*\d+)\b", re.IGNORECASE)

#: 堆栈帧行。
_STACK_FRAME_RE = re.compile(r"^\s*at\s+(?P<frame>[\w$.<>]+)\((?P<location>[^)]*)\)\s*$", re.MULTILINE)

#: 非应用帧前缀（JDK / 常见容器与框架）——首个「应用帧」要避开它们。
_NON_APP_FRAME_RE = re.compile(
    r"^(java\.|javax\.|sun\.|jdk\.|org\.springframework\.|org\.apache\.|org\.hibernate\.|"
    r"com\.mysql\.|oracle\.jdbc\.|net\.sf\.|reactor\.|io\.netty\.|kotlin\.|scala\.)",
    re.IGNORECASE,
)

#: 噪声前缀（中文长句剥离对象）。
_NOISE_PREFIX_RES: Tuple[re.Pattern, ...] = (
    re.compile(r"^【[^】\n]{0,20}】\s*"),                      # 【错误】【告警】等
    re.compile(r"^(系统提示|系统通知|接口监控|运维告警)\s*[:：,，]?\s*"),  # 系统提示：...
    re.compile(r"(?i)^trace\s*id\s*[:：]\s*\S+\s*"),            # Trace ID: xxx
    re.compile(r"^error\s*[:：]\s*", re.IGNORECASE),             # error: ...
)

#: HTML 标签与脚本块。
_SCRIPT_BLOCK_RE = re.compile(r"(?is)<script\b.*?</script\s*>")
_TAG_RE = re.compile(r"(?s)<[^>]+>")
_HTML_HINT_RE = re.compile(r"(?i)<\s*(html|body|head|title|div|p|table)\b")


@dataclass(frozen=True)
class Fragment:
    """规范化文本里的一个关键片段及其在**原文**中的字符起止偏移（回指用）。"""

    kind: str
    text: str
    start: int
    end: int

    def to_dict(self) -> dict:
        return {"kind": self.kind, "text": self.text, "start": self.start, "end": self.end}


@dataclass
class CleanResult:
    """一次清洗的结果。"""

    form: str
    normalized_text: str
    fragments: List[Fragment] = field(default_factory=list)
    exception_type: str = ""
    app_frame: str = ""
    sql_error_code: str = ""
    script_blocks: int = 0
    encoding: str = ""
    unparseable: bool = False
    failure_code: str = ""
    failure_message: str = ""

    def to_dict(self) -> dict:
        return {
            "form": self.form,
            "normalized_text": self.normalized_text,
            "fragments": [f.to_dict() for f in self.fragments],
            "exception_type": self.exception_type,
            "app_frame": self.app_frame,
            "sql_error_code": self.sql_error_code,
            "script_blocks": self.script_blocks,
            "encoding": self.encoding,
            "unparseable": self.unparseable,
            "failure_code": self.failure_code,
            "failure_message": self.failure_message,
        }


def _decode_bytes(raw: bytes) -> Tuple[str, str, str]:
    """编码兜底：UTF-8 → GB18030；都失败返回 (空, 空, 错误说明)。"""
    for encoding in _ENCODINGS:
        try:
            return raw.decode(encoding), encoding, ""
        except UnicodeDecodeError:
            continue
    return "", "", "既非 UTF-8 也非 GB18030，标为不可解析"


def _detect_form(text: str) -> str:
    if _HTML_HINT_RE.search(text):
        return FORM_HTML
    lines = text.splitlines()
    frame_hits = sum(1 for line in lines if _STACK_FRAME_RE.match(line))
    if frame_hits >= 1 and any(_EXCEPTION_MARK_RE.search(line) for line in lines[:3]):
        return FORM_STACK
    if re.search(r"[\u4e00-\u9fff]", text):
        return FORM_CHINESE
    return FORM_PLAIN


def _extract_exception_marks(text: str) -> List[Fragment]:
    fragments: List[Fragment] = []
    for match in _EXCEPTION_MARK_RE.finditer(text):
        fragments.append(Fragment(kind="exception_mark", text=match.group(0),
                                  start=match.start(), end=match.end()))
    return fragments


def _clean_html(text: str) -> Tuple[str, List[Fragment], int]:
    """HTML 错误页：去标签取可见文本，保留脚本块计数与异常类型标记片段。"""
    script_blocks = len(_SCRIPT_BLOCK_RE.findall(text))
    marks = _extract_exception_marks(text)
    visible = _TAG_RE.sub(" ", text)
    visible = re.sub(r"[ \t\r\f\v]+", " ", visible)
    visible = re.sub(r"\n\s*\n+", "\n", visible)
    return visible.strip(), marks, script_blocks


def _clean_stack(text: str) -> Tuple[str, List[Fragment], str, str]:
    """堆栈片段：异常类型行、首个应用帧、SQL 错误码。"""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    exception_type = ""
    exception_line = ""
    for line in lines:
        mark = _EXCEPTION_MARK_RE.search(line)
        if mark and not exception_type:
            exception_type = mark.group(0)
            exception_line = line
            break
        if ":" in line and re.match(r"^[A-Za-z][\w$.]*(?:Exception|Error)", line):
            exception_type = line.split(":", 1)[0].strip()
            exception_line = line
            break

    app_frame = ""
    frame_fragment: Optional[Fragment] = None
    for match in _STACK_FRAME_RE.finditer(text):
        frame = match.group("frame")
        if not _NON_APP_FRAME_RE.match(frame):
            app_frame = f"at {frame}({match.group('location')})"
            # 片段文本用匹配原文（含行首制表符），保证 [start, end) 切回原文一致
            frame_fragment = Fragment(kind="app_frame", text=match.group(0),
                                      start=match.start(), end=match.end())
            break

    sql_match = _SQL_CODE_RE.search(text)
    sql_fragment = (Fragment(kind="sql_code", text=sql_match.group(0),
                             start=sql_match.start(), end=sql_match.end())
                    if sql_match else None)

    key_lines = [exception_line] if exception_line else []
    if app_frame:
        key_lines.append(app_frame)
    if sql_fragment:
        key_lines.append(f"SQL 错误码：{sql_fragment.text}")
    normalized = "\n".join(key_lines) if key_lines else text.strip()

    fragments: List[Fragment] = []
    if sql_fragment:
        fragments.append(sql_fragment)
    if frame_fragment:
        fragments.append(frame_fragment)
    return normalized, fragments, exception_type, app_frame


def _normalize_fullwidth(text: str) -> str:
    """全角半角统一：全角字母数字与常见全角标点 → 半角（仅用于规范化匹配文本）。"""
    out: List[str] = []
    for ch in text:
        code = ord(ch)
        if code == 0x3000:  # 全角空格
            out.append(" ")
        elif 0xFF01 <= code <= 0xFF5E:  # 全角标点与字母数字
            out.append(chr(code - 0xFEE0))
        else:
            out.append(ch)
    return "".join(out)


#: 公开别名：归簇键第 3 级退化的「错误文案标准串」复用同一口径（clean.py 与
#: cluster_keys.py 必须用同一套文本标准化，否则同一文案会切出两个键）。
normalize_fullwidth = _normalize_fullwidth


def _clean_chinese(text: str) -> Tuple[str, List[Fragment]]:
    """中文长句：噪声前缀剥离（留偏移）→ 全角半角统一 → 空白折叠。"""
    fragments: List[Fragment] = []
    head = text
    consumed = 0  # head 相对原文已消耗的字符数：片段偏移要记在原文坐标系上
    changed = True
    while changed:
        changed = False
        for pattern in _NOISE_PREFIX_RES:
            match = pattern.match(head)
            if match and match.group(0).strip():
                fragments.append(Fragment(kind="noise_prefix", text=match.group(0),
                                          start=consumed, end=consumed + match.end()))
                head = head[match.end():]
                consumed += match.end()
                changed = True
                break

    normalized = _normalize_fullwidth(head)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized, fragments


def clean_error_text(raw: "str | bytes") -> CleanResult:
    """清洗一条错误文案：三形态统一 + 编码兜底 + 原文片段偏移保留。"""
    if isinstance(raw, (bytes, bytearray)):
        text, encoding, decode_error = _decode_bytes(bytes(raw))
        if decode_error:
            return CleanResult(
                form=FORM_PLAIN, normalized_text="", unparseable=True,
                failure_code="ROW_UNDECODABLE", failure_message=decode_error, encoding=encoding,
            )
    else:
        text = raw or ""
        encoding = "str"

    if not text.strip():
        return CleanResult(
            form=FORM_PLAIN, normalized_text="", unparseable=True,
            failure_code="TEXT_EMPTY", failure_message="错误文案为空，标为不可解析", encoding=encoding,
        )

    form = _detect_form(text)
    fragments: List[Fragment] = _extract_exception_marks(text)
    script_blocks = 0

    if form == FORM_HTML:
        normalized, marks, script_blocks = _clean_html(text)
        fragments = marks
    elif form == FORM_STACK:
        normalized, stack_frags, exception_type, app_frame = _clean_stack(text)
        fragments = stack_frags or fragments
        sql_match = _SQL_CODE_RE.search(text)
        return CleanResult(
            form=FORM_STACK, normalized_text=normalized, fragments=fragments,
            exception_type=exception_type, app_frame=app_frame,
            sql_error_code=sql_match.group(0) if sql_match else "",
            encoding=encoding,
        )
    elif form == FORM_CHINESE:
        normalized, cn_frags = _clean_chinese(text)
        fragments = cn_frags + fragments
    else:
        normalized = re.sub(r"\s+", " ", text).strip()

    # 片段偏移必须能在原文里切回原文（回指纪律）：逐个校验，切不回的不进 fragments
    verified: List[Fragment] = []
    for fragment in fragments:
        if 0 <= fragment.start < fragment.end <= len(text) and text[fragment.start:fragment.end] == fragment.text:
            verified.append(fragment)

    return CleanResult(
        form=form, normalized_text=normalized, fragments=verified,
        script_blocks=script_blocks,
        encoding=encoding,
    )