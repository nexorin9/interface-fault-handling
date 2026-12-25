"""任务 49：故障簇表测试（粘性表头 / 分页 / 空态给下一步动作 / 导出）。

断言组对齐 task.json id 49 的 steps：分页边界（199 / 200 / 201 行）、导出 CSV
行数与当前页一致；另加列定义、数值列右对齐+等宽、状态列语义色非 emoji、
空态两个下一步动作入口、页大小可调。
"""

from __future__ import annotations

import csv
import os
import re
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QModelIndex, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from ifh.models import FaultFact  # noqa: E402
from ifh.ui.app import CLUSTER_COLUMNS, MainWindow, UiState  # noqa: E402
from ifh.ui.controller import WorkbenchController  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]"
)


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    yield instance


@pytest.fixture()
def window(app):
    win = MainWindow(mode="light", state=UiState.DEFAULT)
    win.resize(1440, 900)
    win.show()
    app.processEvents()
    yield win
    win.close()


def _facts_for_clusters(count: int) -> list[FaultFact]:
    """count 个互不同簇的事实（每个簇一条），压分页边界。"""
    facts = []
    for i in range(count):
        facts.append(FaultFact(
            fact_id=f"pf-{i:04d}",
            event_time=f"2026-12-{1 + (i % 28):02d}T08:00:00+08:00",
            ingest_time=f"2026-12-{1 + (i % 28):02d}T08:05:00+08:00",
            interface_code=f"IFACE-{i:04d}",
            caller_system="ESB",
            raw_error_code="ORA-12154",
            normalized_error_code="CONN_TIMEOUT",
            error_text=f"接口 {i} 连接超时",
            payload_digest=f"d{i:04d}" + "0" * 12,
            payload_shape="seq",
            source_ref="drop.csv",
            source_line=i + 2,
            batch_date="2026-12-01",
            source_kind="file_drop",
            state="待确认",
            summary=f"接口 {i} 连接超时",
        ))
    return facts


def _attach(window, facts) -> WorkbenchController:
    controller = WorkbenchController(window, facts=facts)
    window.attach_controller(controller)
    return controller


# ---------------------------------------------------------------- 列定义与粘性表头


def test_columns_and_sticky_header(window):
    """粘性表头与列定义：故障簇/接口码/错误码/复发次数/最近出现/状态 六列。"""
    _attach(window, _facts_for_clusters(5))
    header = window.cluster_table.horizontalHeader()
    assert not header.isHidden(), "表头必须可见（滚动时粘性保留）"
    names = [CLUSTER_COLUMNS[i][0] for i in range(len(CLUSTER_COLUMNS))]
    assert names == ["故障簇", "接口码", "归一错误码", "复发", "最近出现", "状态"]
    # 表头数据与列定义一致，滚动到底表头仍在（粘性）
    for i, name in enumerate(names):
        assert window.cluster_model.headerData(i, Qt.Horizontal) == name
    window.cluster_table.scrollToBottom()
    assert not header.isHidden()
    assert window.cluster_table.verticalHeader().isVisible() is False  # 行号头隐藏（信息密度）


def test_numeric_column_right_aligned_mono(window):
    """数值列（复发次数）右对齐 + 等宽字体（Qt 侧等价 tabular-nums）。"""
    _attach(window, _facts_for_clusters(3))
    recurrence_col = 3  # CLUSTER_COLUMNS 中「复发」列
    index = window.cluster_model.index(0, recurrence_col)
    assert window.cluster_model.data(index, Qt.TextAlignmentRole) == \
        int(Qt.AlignRight | Qt.AlignVCenter)
    font = window.cluster_model.data(index, Qt.FontRole)
    assert font is not None and font.fixedPitch()
    # 文本列左对齐
    text_index = window.cluster_model.index(0, 0)
    assert window.cluster_model.data(text_index, Qt.TextAlignmentRole) == \
        int(Qt.AlignLeft | Qt.AlignVCenter)


def test_status_column_semantic_color_not_emoji(window):
    """状态列用语义四色而非 emoji 作图标（颜色 + 文字双编码）。"""
    _attach(window, _facts_for_clusters(3))
    status_col = len(CLUSTER_COLUMNS) - 1
    index = window.cluster_model.index(0, status_col)
    text = window.cluster_model.data(index, Qt.DisplayRole)
    assert text == "待确认"  # 文字承载含义
    assert not EMOJI_RE.search(text), "状态列不得用 emoji"
    color = window.cluster_model.data(index, Qt.ForegroundRole)
    assert color, "状态列应带语义色"
    # 已登记态用成功色（与待确认的警告色不同）
    from dataclasses import replace

    rows = list(window.cluster_model._rows)
    rows[0] = replace(rows[0], state="已登记(持回执号)")
    window.cluster_model.set_rows(rows)
    index = window.cluster_model.index(0, status_col)
    color2 = window.cluster_model.data(index, Qt.ForegroundRole)
    assert color2 and color2 != color


# ---------------------------------------------------------------- 分页边界


@pytest.mark.parametrize("count,expected_pages,expected_first_page_rows", [
    (199, 1, 199),
    (200, 1, 200),
    (201, 2, 200),
])
def test_pagination_boundaries(window, count, expected_pages, expected_first_page_rows):
    """分页边界：199 / 200 行一页放得下；201 行分两页（200 + 1）。"""
    controller = _attach(window, _facts_for_clusters(count))
    assert controller.page_count == expected_pages
    assert len(controller.page_clusters) == expected_first_page_rows
    assert window.cluster_model.rowCount() == expected_first_page_rows
    assert f"第 1/{expected_pages} 页" in window.page_label.text()

    if expected_pages == 2:
        assert controller.next_page() is True
        assert len(controller.page_clusters) == count - 200
        assert window.cluster_model.rowCount() == count - 200
        # 末页再下一页不越界
        assert controller.next_page() is False
        assert controller.prev_page() is True
        assert len(controller.page_clusters) == 200


def test_page_size_adjustable(window):
    """页大小可调：201 簇按 50/页 → 5 页；按 500/页 → 1 页。"""
    controller = _attach(window, _facts_for_clusters(201))
    controller.set_page_size(50)
    assert controller.page_count == 5
    assert len(controller.page_clusters) == 50
    assert controller.next_page() and len(controller.page_clusters) == 50
    controller.set_page_size(500)
    assert controller.page_count == 1
    assert len(controller.page_clusters) == 201
    with pytest.raises(ValueError):
        controller.set_page_size(0)


def test_page_size_combo_drives_pagination(window):
    """页大小下拉控件接线：选「50 条/页」生效。"""
    controller = _attach(window, _facts_for_clusters(201))
    window.page_size_combo.setCurrentText("50 条/页")
    app = QApplication.instance()
    app.processEvents()
    assert controller.page_size == 50
    assert len(controller.page_clusters) == 50


# ---------------------------------------------------------------- 空态与导出


def test_empty_state_offers_next_actions(window):
    """空态给下一步动作：去投递目录放当日流水 / 先跑一次采集，不是一句「暂无数据」。"""
    controller = _attach(window, [])
    assert window.cluster_model.rowCount() == 0
    assert window.cluster_stack.currentIndex() == 1
    title = window.overlay_title.text()
    action = window.overlay_action.text()
    assert "去投递目录放当日流水" in action
    assert window.overlay_action.isEnabled()
    assert title and "暂无数据" not in title
    assert "故障簇" in title, "空态标题要说清「没有可检索的故障簇」"
    # 依据卡区给引导文案（无先例说明）而不是空白
    texts = [c.text() for c in window.evidence_container.findChildren(QLabel)]
    assert any(t.strip() for t in texts), "依据卡区应有引导文案"


def test_export_csv_matches_current_page(window, tmp_path):
    """导出 CSV 行数与当前页一致（与台账导出共用同一写入器）。"""
    controller = _attach(window, _facts_for_clusters(201))
    export_path = tmp_path / "page.csv"
    window.export_action = lambda: controller.export_current_page(export_path)

    # 第 1 页导出：200 行数据 + 表头
    window.export_button.click()
    app = QApplication.instance()
    app.processEvents()
    with export_path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    assert len(rows) == 201
    assert rows[0] == ["故障簇", "接口码", "归一错误码", "复发次数", "最近出现", "状态"]

    # 第 2 页导出：1 行数据
    controller.next_page()
    window.export_button.click()
    app.processEvents()
    with export_path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows2 = list(csv.reader(handle))
    assert len(rows2) == 2


def test_export_shared_writer_with_ledger(window, tmp_path):
    """簇表导出与台账导出共用同一 CSV 写入器（BOM + CRLF + 表头一致风格）。"""
    from ifh.engine.evidence import export_ledger, write_csv_table
    from ifh.models import EvidenceCard, EvidenceConclusion

    controller = _attach(window, _facts_for_clusters(3))
    cluster_path = tmp_path / "clusters.csv"
    controller.export_current_page(cluster_path)

    card = EvidenceCard(
        card_id="card-x", interface_code="IFACE-0000", normalized_error_code="CONN_TIMEOUT",
        summary="s", conclusions=[EvidenceConclusion(
            fact_id="f", conclusion="c", handled_by="E1", occurred_at="t",
            source_ref="drop.csv", source_line=2, confidence=0.5,
        )],
    )
    ledger_path = tmp_path / "ledger.csv"
    export_ledger([card], ledger_path, fmt="csv")

    cluster_bytes = cluster_path.read_bytes()
    ledger_bytes = ledger_path.read_bytes()
    # 同一写入器：都带 UTF-8 BOM、都用 CRLF 行结束
    assert cluster_bytes.startswith(b"\xef\xbb\xbf")
    assert ledger_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in cluster_bytes and b"\r\n" in ledger_bytes
    # write_csv_table 直接调用与导出结果一致
    direct = write_csv_table(tmp_path / "direct.csv", ["a"], [["1"]])
    assert direct.read_bytes() == b"\xef\xbb\xbf" + "a\r\n1\r\n".encode("utf-8")
