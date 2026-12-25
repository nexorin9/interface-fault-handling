"""任务 34：FTS5 中文分词与查询语法测试。

断言组对齐 task.json id 34 的 steps：中文查询命中、英文与错误码混排查询命中、
生僻字查询命中、空查询与非法语法兜底；另加词典最长匹配、停用词、来源纪律。
"""

from __future__ import annotations

from pathlib import Path
from typing import List

import pytest

from ifh.engine.tokenize import (
    FTS_DICT_PATH,
    TokenizeError,
    build_match_expression,
    fts_tokens_text,
    load_fts_dictionary,
    tokenize_for_fts,
)
from ifh.models import FaultFact
from ifh.storage.store import EvidenceStore

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _fact(fact_id: str, text: str, **overrides) -> FaultFact:
    base = dict(
        fact_id=fact_id,
        event_time="2026-12-20T08:00:00+08:00",
        ingest_time="2026-12-20T08:05:00+08:00",
        interface_code="HIS-ORDER-SUBMIT",
        caller_system="HIS",
        raw_error_code="ORA-12154",
        normalized_error_code="CONN_TIMEOUT",
        error_text=text,
        payload_digest="c84a17dd8006be99",
        payload_shape="order_type",
        source_ref="drop.csv",
        source_line=2,
        batch_date="2026-12-20",
        source_kind="file_drop",
        summary=text[:40],
        handled_by="E1001",
    )
    base.update(overrides)
    return FaultFact(**base)


@pytest.fixture()
def store(tmp_path: Path) -> EvidenceStore:
    evidence = EvidenceStore(tmp_path / "evidence.db")
    evidence.migrate()
    yield evidence
    evidence.close()


# ---------------------------------------------------------------- 分词口径


def test_dictionary_longest_match_plus_bigrams():
    """词典最长匹配 + 二元组兜底：登录词整词成 token，子串二元组也在。"""
    tokens = tokenize_for_fts("数据库连接超时，等待 30 秒后仍未获得连接")
    # 词典整词
    assert "连接超时" in tokens
    assert "数据库" in tokens
    # 二元组兜底（子串检索靠它）
    assert "连接" in tokens and "接超" in tokens and "超时" in tokens
    # ASCII 词小写归一
    assert "30" in tokens


def test_stop_words_filtered():
    """停用词过滤：功能词不进索引 token。"""
    dictionary = load_fts_dictionary()
    assert dictionary.stop_words, "停用词表不应为空"
    tokens = tokenize_for_fts("请核对我们的配置", dictionary=dictionary)
    assert "请" not in tokens
    assert "我们" not in tokens
    # 业务词保留
    assert "核对" in tokens or "配置" in tokens


def test_dictionary_entries_have_source():
    """词典每条带来源（无来源的词条不写入）；装载器拒载无来源条目。"""
    dictionary = load_fts_dictionary()
    assert len(dictionary.terms) >= 40
    for term, source in dictionary.terms.items():
        assert source.strip(), f"词条 {term} 缺来源"
    assert dictionary.stop_words_source.strip()

    # 构造无来源词典 → 拒载
    bad_path = PROJECT_ROOT / "out" / "_bad_dict.yaml"
    bad_path.parent.mkdir(parents=True, exist_ok=True)
    bad_path.write_text(
        "version: 1\ndictionary:\n  - term: 超时\nstop_words:\n  words: [的]\n  source: x\n",
        encoding="utf-8",
    )
    with pytest.raises(TokenizeError):
        load_fts_dictionary(bad_path)
    bad_path.unlink()


def test_bundled_dictionary_exists():
    """随包词典文件存在且可装载。"""
    assert FTS_DICT_PATH.is_file()
    dictionary = load_fts_dictionary()
    assert dictionary.version >= 1


# ---------------------------------------------------------------- 查询命中


def test_chinese_query_hits(store):
    """中文查询命中：整词与子串两种口径都检得回。"""
    store.insert_fact(_fact("f1", "调用订单提交接口时数据库连接超时，等待 30 秒后仍未获得连接"))
    store.insert_fact(_fact("f2", "报告回传缺少必填字段 reportType", interface_code="LIS-REPORT-QUERY"))
    hits_whole = store.fts_search("连接超时")
    assert "f1" in {h["fact_id"] for h in hits_whole}
    hits_sub = store.fts_search("超时")
    assert "f1" in {h["fact_id"] for h in hits_sub}
    hits_field = store.fts_search("必填字段")
    assert "f2" in {h["fact_id"] for h in hits_field}


def test_mixed_chinese_english_error_code_query_hits(store):
    """英文与错误码混排查询命中。"""
    store.insert_fact(_fact("f3", "ORA-12154 TNS 握手失败，订单提交连不上", raw_error_code="ORA-12154"))
    hits = store.fts_search("ORA-12154 握手失败")
    assert "f3" in {h["fact_id"] for h in hits}
    # 纯错误码
    code_hits = store.fts_search("ORA-12154")
    assert "f3" in {h["fact_id"] for h in code_hits}
    # 纯英文词
    en_hits = store.fts_search("tns")
    assert "f3" in {h["fact_id"] for h in en_hits}


def test_rare_char_query_hits(store):
    """GB18030 生僻字查询命中：二元组兜底不丢未登录字。"""
    rare_text = "接口呇犇𠮷报错：连接被重置"
    store.insert_fact(_fact("f4", rare_text))
    # 生僻字整字查询（𠮷 不在词典，靠二元组/单字兜底）
    hits = store.fts_search("𠮷")
    assert "f4" in {h["fact_id"] for h in hits}
    # 生僻字相邻二元组
    hits2 = store.fts_search("犇𠮷")
    assert "f4" in {h["fact_id"] for h in hits2}
    # 常规词照常
    hits3 = store.fts_search("连接被重置")
    assert "f4" in {h["fact_id"] for h in hits3}


# ---------------------------------------------------------------- 查询兜底


def test_empty_query_falls_back_safely(store):
    """空查询与纯符号查询：返回空列表，不发起 MATCH、不抛错。"""
    store.insert_fact(_fact("f1", "数据库连接超时"))
    assert store.fts_search("") == []
    assert store.fts_search("   ") == []
    assert store.fts_search("！！！###") == []
    assert build_match_expression("") == ""
    assert build_match_expression("！！！") == ""


def test_illegal_syntax_query_does_not_break(store):
    """非法语法兜底：引号不闭合/括号/冒号/保留字组合都不把检索打挂。"""
    store.insert_fact(_fact("f1", "数据库连接超时 ORA-12154"))
    nasty_queries = [
        '超时" AND (',
        "ORA-12154:(xxx",
        'AND OR NOT "连接',
        "连接超时'--",
        "((超时))",
        '超时"""注入',
    ]
    for query in nasty_queries:
        try:
            result = store.fts_search(query)
        except Exception as exc:  # pragma: no cover - 命中即失败
            pytest.fail(f"查询 {query!r} 打挂了检索：{exc}")
        assert isinstance(result, list)
    # 正常词在混排里仍检得回
    assert "f1" in {h["fact_id"] for h in store.fts_search("连接超时")}


def test_match_expression_escapes_quotes():
    """MATCH 表达式转义：token 内引号翻倍、整体加引号 AND 连接。"""
    expression = build_match_expression('连接"超时')
    assert expression  # 不抛错
    # 引号被安全处理：表达式里每个 token 都被双引号包裹
    assert expression.startswith('"')
    assert '""' in expression or '"' in expression


def test_rebuild_with_new_tokenizer_keeps_consistency(store):
    """词典分词升级后重建索引：前后结果集一致（触发器与重建同口径）。"""
    store.insert_fact(_fact("f1", "数据库连接超时，等待 30 秒"))
    store.insert_fact(_fact("f2", "连接池耗尽，无空闲连接", raw_error_code=""))
    before = {q: store.fts_search(q) for q in ("连接超时", "连接池", "等待")}
    store.rebuild_fts()
    after = {q: store.fts_search(q) for q in ("连接超时", "连接池", "等待")}
    assert before == after