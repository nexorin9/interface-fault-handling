"""任务 7：错误码标准化与别名表测试。

断言组对齐 task.json id 7 的 steps：别名命中、别名未命中走 unknown_vendor、
标准化不覆盖原码、别名表每条含来源字段；另加待补清单与降级兜底。
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from ifh.engine.normalize import (
    ALIAS_TABLE_PATH,
    AliasTableError,
    _parse_alias_table,
    clear_pending_registry,
    dump_pending_aliases,
    load_alias_table,
    normalize_error_code,
    pending_unknown_codes,
)
from ifh.models import NormalizeStatus

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _clean_pending():
    clear_pending_registry()
    yield
    clear_pending_registry()


def test_alias_hit_with_source():
    """别名命中：ORA-12154 → CONN_TIMEOUT，状态「精确命中」，来源说明带厂商与出处。"""
    result = normalize_error_code("ORA-12154", "数据库连接超时")
    assert result.normalized_error_code == "CONN_TIMEOUT"
    assert result.status == NormalizeStatus.EXACT.value
    assert result.source_note  # 来源说明非空
    assert "Oracle" in result.source_note or "现场核对" in result.source_note or "厂商手册" in result.source_note


def test_alias_miss_keeps_raw_and_registers_pending():
    """别名未命中：保留原值标「未知厂商码」，不猜语义，自动进待补清单。"""
    result = normalize_error_code("CERT-EXP-77", "证书校验失败", source_ref="drop.csv")
    assert result.normalized_error_code == "CERT-EXP-77"  # 保留原值
    assert result.status == NormalizeStatus.UNKNOWN_VENDOR.value
    pending = pending_unknown_codes()
    assert len(pending) == 1
    assert pending[0]["raw_code"] == "CERT-EXP-77"
    assert pending[0]["count"] == 1
    assert pending[0]["source_refs"] == ["drop.csv"]


def test_pending_registry_accumulates_counts():
    """待补清单：同一未知码累计出现次数，出处去重追加。"""
    normalize_error_code("V-9999", "文案一", source_ref="a.csv")
    normalize_error_code("V-9999", "文案二", source_ref="b.csv")
    normalize_error_code("V-9999", "文案三", source_ref="b.csv")
    pending = pending_unknown_codes()
    assert len(pending) == 1
    assert pending[0]["count"] == 3
    assert pending[0]["source_refs"] == ["a.csv", "b.csv"]


def test_dump_pending_aliases_writes_reviewable_yaml(tmp_path):
    """待补清单可落盘 YAML 供维护人审阅（无来源不写入别名表本体）。"""
    normalize_error_code("POOL-99", "连接池异常", source_ref="drop.csv")
    out = dump_pending_aliases(tmp_path / "pending.yaml")
    text = out.read_text(encoding="utf-8")
    assert "POOL-99" in text
    assert "待补" in text or "pending" in text


def test_standardization_does_not_overwrite_raw_code():
    """标准化不覆盖原始码：采集事件里 raw_error_code 始终留原值，标准化单独成列。"""
    from ifh.adapters.file_drop import read_drop_file

    result = read_drop_file(PROJECT_ROOT / "tests" / "samples" / "drop_normal_8rows.csv")
    ora_events = [e for e in result.events if e.raw_error_code == "ORA-12154"]
    assert ora_events, "样例应含 ORA-12154 行"
    for event in ora_events:
        assert event.raw_error_code == "ORA-12154"  # 原值留存
        assert event.normalized_error_code == "CONN_TIMEOUT"  # 标准化另存
        assert event.normalize_status == NormalizeStatus.EXACT.value


def test_derived_from_text_when_no_code():
    """缺错误码由文案派生：连接池族优先于泛化超时族。"""
    pool = normalize_error_code("", "连接池耗尽，无法获取数据库连接")
    assert pool.normalized_error_code == "CONN_POOL_EXHAUSTED"
    assert pool.status == NormalizeStatus.DERIVED.value

    generic = normalize_error_code("", "调用订单接口时连接超时")
    assert generic.normalized_error_code == "CONN_TIMEOUT"

    # 池内无空闲连接 + 等待超时：特指族（连接池）先命中，不被泛化「超时」抢走
    mixed = normalize_error_code("", "连接池无空闲连接，获取连接等待超时")
    assert mixed.normalized_error_code == "CONN_POOL_EXHAUSTED"


def test_alias_table_yaml_every_entry_has_source():
    """别名表 YAML 每条含来源字段（vendor + source 非空），装载器全量校验。"""
    table = load_alias_table()
    assert table.aliases, "别名表不应为空"
    assert len(table.aliases) >= 17
    for entry in table.aliases:
        assert entry.raw and entry.normalized
        assert entry.vendor.strip(), f"{entry.raw} 缺来源厂商"
        assert entry.source.strip(), f"{entry.raw} 缺来源说明"
    for entry in table.derived:
        assert entry.keyword and entry.normalized
        assert entry.source.strip(), f"派生词 {entry.keyword} 缺来源说明"


def test_parser_rejects_entries_without_source():
    """无来源的别名不写入：装载器对缺来源条目抛 AliasTableError 拒载。"""
    bad_payload = {
        "version": 1,
        "aliases": [
            {"raw": "X-1", "normalized": "SOMETHING", "vendor": "厂商", "source": ""},  # 缺来源
        ],
        "derived_keywords": [],
    }
    with pytest.raises(AliasTableError) as exc_info:
        _parse_alias_table(bad_payload, "test")
    assert "缺来源" in str(exc_info.value)

    bad_derived = {
        "version": 1,
        "aliases": [],
        "derived_keywords": [{"keyword": "超时", "normalized": "CONN_TIMEOUT"}],  # 缺来源
    }
    with pytest.raises(AliasTableError):
        _parse_alias_table(bad_derived, "test")


def test_missing_yaml_falls_back_with_warning(caplog):
    """YAML 缺失：降级内置基线表并打 warning（可观测，不静默）。"""
    caplog.set_level(logging.WARNING, logger="ifh.engine.normalize")
    table = load_alias_table(Path("no-such-alias-table.yaml"))
    assert table.version == 0
    assert any("ORA-12154" == entry.raw for entry in table.aliases)
    assert caplog.records and "降级" in caplog.records[0].message


def test_yaml_is_the_bundled_source():
    """随包别名表存在且可装载（默认路径）。"""
    assert ALIAS_TABLE_PATH.is_file()
    table = load_alias_table()
    assert table.version >= 1
    hit = table.alias_map().get("ORA-12154")
    assert hit and hit[0] == "CONN_TIMEOUT"