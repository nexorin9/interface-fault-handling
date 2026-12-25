"""任务 53：结构化日志与稳定错误码测试。

断言组对齐 task.json id 53 的 steps：每类错误码至少触发一次并落日志、日志中
不含姓名/住院号/手机号；另加运行摘要可输出、错误码表覆盖六类、未知码不静默。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ifh.observability import (
    ERROR_CODES,
    FAILURE_CATEGORIES,
    LEVEL_ERROR,
    RunSummary,
    StructuredLogger,
    category_of,
    resolve_log_dir,
)


# ---------------------------------------------------------------- 错误码表


def test_error_codes_cover_six_categories():
    """六类失败（取数/抽取/归并/检索/写回/模型）各有稳定错误码。"""
    covered = {entry["category"] for entry in ERROR_CODES.values()}
    assert covered == set(FAILURE_CATEGORIES.keys()), "错误码表须覆盖六类"
    # 每类至少一个码
    for prefix, label in FAILURE_CATEGORIES.items():
        codes = [c for c, e in ERROR_CODES.items() if e["category"] == prefix]
        assert codes, f"{label}（{prefix}）类须有错误码"


def test_category_of_stable_and_readable():
    """错误码 → 六类中文类别稳定映射；未知码归「其他」不静默。"""
    assert category_of("COLLECT_TIMEOUT") == "取数"
    assert category_of("WRITEBACK_NOT_CONFIRMED") == "写回"
    assert category_of("MODEL_UNREACHABLE") == "模型"
    assert category_of("SOMETHING_NEW") == "其他"  # 未知前缀归其他（仍落账）


# ---------------------------------------------------------------- 结构化日志


def test_each_category_failure_logged(tmp_path):
    """每类错误码至少触发一次并落日志（JSON 行可回读，级别/类别/模块齐备）。"""
    logger = StructuredLogger(tmp_path, filename="t53.jsonl", batch="batch-53")
    # 六类各取一个码触发
    samples = {
        "COLLECT": "SOURCE_NOT_FOUND",
        "EXTRACT": "EXTRACT_FIELD_MISSING",
        "MERGE": "MERGE_KEY_CONFLICT",
        "RETRIEVE": "RETRIEVE_NO_PRECEDENT",
        "WRITEBACK": "ITSM_TIMEOUT",
        "MODEL": "MODEL_UNREACHABLE",
    }
    for category, code in samples.items():
        logger.log_failure(code, f"module.{category.lower()}", duration_ms=10,
                           context={"step": category})

    rows = logger.read_lines()
    assert len(rows) == 6
    logged_categories = {r["category"] for r in rows}
    assert logged_categories == set(FAILURE_CATEGORIES.values()), "六类各有日志落地"
    for row in rows:
        assert row["level"] == LEVEL_ERROR
        assert row["module"].startswith("module.")
        assert row["batch"] == "batch-53"
        assert row["duration_ms"] == 10
        assert row["ts"]  # 时间落账


def test_log_contains_no_patient_identifiers(tmp_path):
    """日志不含姓名/住院号/手机号：上下文脱敏后落盘。"""
    logger = StructuredLogger(tmp_path, filename="t53-redact.jsonl")
    logger.log_failure(
        "COLLECT_TIMEOUT", "module.collect",
        context={
            "detail": "联系 13812345678 处理，住院号:ZY12345678，患者张三",
            "note": "手机号 13900001111 与身份证 11010519491231002X",
        },
    )
    raw_text = logger.path.read_text(encoding="utf-8")
    # 原值不得落日志
    for leak in ("13812345678", "ZY12345678", "张三", "13900001111", "11010519491231002X"):
        assert leak not in raw_text, f"日志泄漏：{leak}"
    # 占位符在（知道遮过什么类别）
    assert "[手机号已脱敏]" in raw_text
    assert "[姓名已脱敏]" in raw_text


def test_unknown_error_code_not_silent(tmp_path):
    """未知错误码不静默：仍落账（归「其他」）并顶层标注 unknown_error_code。"""
    logger = StructuredLogger(tmp_path, filename="t53-unknown.jsonl")
    entry = logger.log_failure("BRAND_NEW_CODE", "module.x")
    assert entry["category"] == "其他"
    assert entry.get("unknown_error_code") is True


def test_resolve_log_dir_prefers_round_root():
    """日志目录向上找含 task.json 的 round 根 logs/（不进项目子目录）。"""
    log_dir = resolve_log_dir()
    # 本产品运行在 round 根的子目录里 → 日志应落 round 根 logs/
    assert log_dir.name == "logs"
    assert (log_dir.parent / "task.json").exists(), "应解析到 round 根（含 task.json）"


# ---------------------------------------------------------------- 运行摘要


def test_run_summary_renders_steps_and_totals():
    """运行摘要命令：本次运行各步骤条数/失败数/耗时 + 合计可输出。"""
    summary = RunSummary()
    summary.add_step("collect", count=8, failures=2, duration_ms=120,
                     error_codes=["ROW_UNDECODABLE"])
    summary.add_step("extract", count=6, failures=0, duration_ms=45)
    summary.add_step("writeback", count=1, failures=1, duration_ms=30000,
                     error_codes=["ITSM_TIMEOUT"])

    text = summary.render()
    assert "collect" in text
    assert "ROW_UNDECODABLE" in text  # 错误码进摘要
    assert "失败" in text and "耗时" in text
    assert "合计" in text
    # 合计正确（数值口径以 to_dict 为准，渲染含对齐空格不做逐字断言）
    assert summary.total_count == 15
    assert summary.total_failures == 3
    assert summary.total_duration_ms == 30165

    payload = summary.to_dict()
    assert payload["total_count"] == 15
    assert len(payload["steps"]) == 3
    assert payload["started_at"]