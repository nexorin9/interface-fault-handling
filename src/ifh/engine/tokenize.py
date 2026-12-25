"""FTS5 中文分词与查询语法（任务 34）。

分词口径＝**词典最长匹配 + 二元组兜底**，两路同时进索引：

- 词典最长匹配：``fts_dict.yaml`` 的登录词整词成 token（提升排序精度）；
- 二元组兜底：中文段的所有相邻双字组合都进索引——**未登录字与 GB18030 生僻字
  不丢**（任意字节序列都有二元组定义），子串检索也能命中；
- ASCII 按词切分（错误码/英文文案），小写归一；
- 停用词过滤（功能词表，来源见 fts_dict.yaml）。

查询语法转义：用户输入经同一分词器切开后逐 token 加双引号（内部引号按 FTS5
规则翻倍），再以 AND 连接——**引号、括号、冒号、AND/OR/NOT 等保留字都不会把
检索打挂**；空查询/纯符号查询返回空 token 列表，由调用方决定兜底行为。

词典与停用词集中配置在 ``fts_dict.yaml``（人工维护、逐条带来源）；无来源条目
拒载（``TokenizeError``），与别名表同一维护纪律。分词函数必须确定性：触发器内
经 ``ifh_fts_tokens`` 注册调用（SQLite 要求触发器内函数 deterministic）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set

#: 词典配置文件路径（与模块同目录）。
FTS_DICT_PATH = Path(__file__).resolve().with_name("fts_dict.yaml")

#: ASCII 词（错误码/英文文案）：字母数字下划线连字符。
_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_-]+")

#: 中文段（基本区 + 扩展 A + 兼容区，覆盖 GB18030 生僻字）。
#: 覆盖 GB18030 全部汉字平面：扩展 A（U+3400–U+4DBF）、基本区（U+4E00–U+9FFF）、
#: 兼容区（U+F900–U+FAFF）、扩展 B 及以上（U+20000–U+2FFFF，4 字节码位，𠮷 在此区）。
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002FFFF]+")

#: 生僻字判定：扩展 A / 兼容区 / 扩展 B 及以上（GB18030 生僻字集中在这几区）。
#: 生僻字额外发单字 token——二元组覆盖不了「只查一个生僻字」的场景。
_RARE_CJK_RE = re.compile(r"[\u3400-\u4dbf\uf900-\ufaff\U00020000-\U0002FFFF]")


class TokenizeError(RuntimeError):
    """词典配置损坏或含无来源条目：硬失败，不静默降级。"""


@dataclass
class FtsDictionary:
    """装载后的词典与停用词。"""

    version: int = 1
    terms: Dict[str, str] = field(default_factory=dict)   # term → source
    stop_words: Set[str] = field(default_factory=set)
    stop_words_source: str = ""
    max_term_len: int = 1

    def is_stop(self, token: str) -> bool:
        return token in self.stop_words


_DICTIONARY_CACHE: Optional[FtsDictionary] = None


def load_fts_dictionary(path: Optional[Path] = None) -> FtsDictionary:
    """装载词典（默认路径带缓存）。YAML 缺失 → 空词典（二元组兜底仍可工作）+ 空来源标记；
    含无来源词条 → 抛 TokenizeError 拒载。"""
    global _DICTIONARY_CACHE
    target = Path(path) if path else FTS_DICT_PATH
    if path is None and _DICTIONARY_CACHE is not None:
        return _DICTIONARY_CACHE

    dictionary = FtsDictionary()
    if not target.is_file():
        dictionary.stop_words_source = "（词典文件缺失，仅二元组兜底）"
        if path is None:
            _DICTIONARY_CACHE = dictionary
        return dictionary

    try:
        import yaml  # noqa: PLC0415
    except ImportError as exc:
        raise TokenizeError(f"装载 FTS 词典需要 PyYAML：{exc}") from exc
    try:
        payload = yaml.safe_load(target.read_text(encoding="utf-8"))
    except Exception as exc:
        raise TokenizeError(f"FTS 词典 YAML 解析失败（{target}）：{exc}") from exc

    if not isinstance(payload, dict):
        raise TokenizeError(f"FTS 词典格式错误（{target}）：顶层不是映射")

    for i, item in enumerate(payload.get("dictionary") or []):
        if not isinstance(item, dict):
            raise TokenizeError(f"FTS 词典第 {i + 1} 条不是映射（{target}）")
        term = str(item.get("term", "")).strip()
        source = str(item.get("source", "")).strip()
        if not term:
            raise TokenizeError(f"FTS 词典第 {i + 1} 条缺 term（{target}）")
        if not source:
            raise TokenizeError(f"FTS 词典词条 {term!r} 缺来源说明：无来源的词条不写入（{target}）")
        dictionary.terms[term] = source

    stop = payload.get("stop_words") or {}
    if isinstance(stop, dict):
        dictionary.stop_words = {str(w).strip() for w in (stop.get("words") or []) if str(w).strip()}
        dictionary.stop_words_source = str(stop.get("source", "")).strip()
    elif isinstance(stop, list):
        dictionary.stop_words = {str(w).strip() for w in stop if str(w).strip()}

    dictionary.max_term_len = max((len(t) for t in dictionary.terms), default=1)
    if path is None:
        _DICTIONARY_CACHE = dictionary
    return dictionary


def _segment_cjk_run(run: str, dictionary: FtsDictionary) -> List[str]:
    """中文段分词：二元组兜底 + 生僻字单字 + 词典全位置最长匹配。

    词典走**全位置扫描**（每个位置发从该位起的最长登录词，允许重叠），而不是
    贪心切分——贪心切分会把「缺少必填字段」整词吃掉，导致查询「必填字段」的
    词典 token 在索引里缺失、AND 匹配落空；全位置扫描保证查询里的登录词
    只要在原文出现过就必在索引里。
    """
    tokens: List[str] = []
    # 二元组兜底：所有相邻双字（保证子串与生僻字可检索）
    if len(run) == 1:
        tokens.append(run)
    else:
        tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
    # 生僻字单字兜底：扩展区字符额外发单字 token（GB18030 生僻字不丢）
    for char in run:
        if _RARE_CJK_RE.match(char):
            tokens.append(char)
    # 词典全位置最长匹配：整词 token 提升排序精度，且与查询侧口径一致
    max_len = dictionary.max_term_len
    n = len(run)
    for i in range(n):
        for length in range(min(max_len, n - i), 1, -1):
            candidate = run[i:i + length]
            if candidate in dictionary.terms:
                tokens.append(candidate)
                break
    return tokens


def tokenize_for_fts(text: str, *, dictionary: Optional[FtsDictionary] = None) -> List[str]:
    """检索文本 → 分词列表（词典最长匹配 + 二元组兜底 + 停用词过滤）。"""
    if not text:
        return []
    dic = dictionary if dictionary is not None else load_fts_dictionary()
    tokens: List[str] = []
    # ASCII 词
    tokens.extend(match.group(0).lower() for match in _ASCII_WORD_RE.finditer(text))
    # 中文段：先按非中文字符切段，再逐段分词
    for segment in _split_cjk_segments(text):
        tokens.extend(_segment_cjk_run(segment, dic))
    # 停用词过滤 + 去重保序
    seen: Set[str] = set()
    unique: List[str] = []
    for token in tokens:
        if token in seen or dic.is_stop(token):
            continue
        seen.add(token)
        unique.append(token)
    return unique


def _split_cjk_segments(text: str) -> List[str]:
    """按中文字符段切分（保留段内顺序）。"""
    return [m.group(0) for m in _CJK_RUN_RE.finditer(text)]


def fts_tokens_text(*parts: object) -> str:
    """多字段拼接分词：错误文案 + 摘要 + 接口码 + 原始码 + 标准化码 + 报文形状。"""
    joined = " ".join(str(part) for part in parts if part)
    return " ".join(tokenize_for_fts(joined))


def build_match_expression(query: str, *, limit_tokens: int = 32) -> str:
    """用户查询 → FTS5 MATCH 表达式（语法转义）。

    - 经同一分词器切 token（引号/括号/冒号/保留字在切分中自然被剥离或成为普通词）；
    - 每个 token 用双引号包裹（内部双引号按 FTS5 规则翻倍）；
    - AND 连接；token 数超 ``limit_tokens`` 截断（防超长查询拖垮检索）；
    - 空查询返回空串，由调用方兜底（不发起 MATCH）。
    """
    tokens = tokenize_for_fts(query)[:limit_tokens]
    if not tokens:
        return ""
    escaped = [token.replace('"', '""') for token in tokens]
    return " AND ".join(f'"{token}"' for token in escaped)


def register_fts_function(connection) -> None:
    """把分词函数注册进 SQLite 连接（触发器同步维护索引用）。"""
    connection.create_function("ifh_fts_tokens", -1, fts_tokens_text, deterministic=True)
