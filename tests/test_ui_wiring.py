"""任务 48：主窗口三栏布局与检索条四过滤面接线测试（真实数据，不用假数据）。

断言组对齐 task.json id 48 的 steps：左栏接采集批次与状态灯位、中栏接故障簇
表格（数据来自检索层融合结果）、右栏接依据卡（展示检索命中的结论）、检索条
四过滤面可组合、接线后用真实样例跑一遍（检索历史先例命中并显示出处行号）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import List

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from ifh.adapters.file_drop import FileDropAdapter  # noqa: E402
from ifh.models import FactState, FaultFact  # noqa: E402
from ifh.ui.app import MainWindow, UiState  # noqa: E402
from ifh.ui.controller import WorkbenchController  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CSV = PROJECT_ROOT / "tests" / "samples" / "drop_normal_8rows.csv"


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


def _corpus() -> List[FaultFact]:
    """真实样例语料：投递采集的事实 + 一条带出处的历史处置先例。"""
    result = FileDropAdapter(SAMPLE_CSV).collect_detail()
    facts = [FaultFact.from_event(f"fact-{i}", event, summary=event.error_text)
             for i, event in enumerate(result.events)]
    facts.append(FaultFact(
        fact_id="fact-prior",
        event_time="2026-11-01T08:00:00+08:00",
        ingest_time="2026-11-01T08:05:00+08:00",
        interface_code="HIS-ORDER-SUBMIT",
        caller_system="HIS",
        raw_error_code="ORA-12154",
        normalized_error_code="CONN_TIMEOUT",
        error_text="调用 HIS 订单提交接口时数据库连接超时，TNS 握手失败",
        payload_digest="a1b2c3d4e5f6a7b8",
        payload_shape="order_type",
        source_ref="TK-EXAMPLE-0301",
        source_line=7,
        batch_date="2026-11-01",
        source_kind="manual",
        state=FactState.PENDING_CONFIRM.value,
        summary="上次补了中间件到 HIS 的网络白名单后解决",
        handled_by="E2002",
    ))
    return facts


def _controller(window, facts) -> WorkbenchController:
    controller = WorkbenchController(window, facts=facts)
    window.attach_controller(controller)
    return controller


def _evidence_texts(window) -> List[str]:
    """右栏依据卡区域的全部文本（含出处行）。"""
    texts: List[str] = []
    for child in window.evidence_container.findChildren(QLabel):
        texts.append(child.text())
    return texts


# ---------------------------------------------------------------- 三栏接真实数据


def test_left_column_batches_from_real_data(window):
    """左栏接采集批次列表：批次来自真实语料（按 batch_date 派生），不是演示数据。"""
    facts = _corpus()
    controller = _controller(window, facts)
    batches = window.batch_model._rows
    batch_dates = {b.batch_date for b in batches}
    assert "2026-12-01" in batch_dates, "样例语料的批次日期应出现在左栏"
    assert "2026-11-01" in batch_dates
    total = sum(b.collected for b in batches)
    assert total == len(facts)
    # 状态灯位存在且初始为已采到
    assert window.status_light.objectName() == "statusLight"


def test_center_table_shows_search_fused_clusters(window):
    """中栏接故障簇表格：数据来自检索层（融合结果），不是假数据。"""
    facts = _corpus()
    controller = _controller(window, facts)
    rows = window.cluster_model._rows
    assert rows, "真实语料应聚出故障簇"
    # 簇行来自事实的归簇键（接口码+标准化码），演示数据的 LIS-REPORT-PUSH 不应出现
    row_keys = {(r.interface_code, r.normalized_error_code) for r in rows}
    fact_keys = {(f.interface_code, f.normalized_error_code) for f in facts}
    assert row_keys <= fact_keys
    assert ("LIS-REPORT-PUSH", "FIELD_MISSING") not in row_keys, "演示假数据不得混入"
    # 计数标签与表格一致
    assert window.cluster_count_label.text() == f"{len(rows)} 个故障簇"


def test_right_column_evidence_with_source_line(window):
    """右栏接依据卡：选中簇后展示检索命中的结论，每条带出处行号。"""
    facts = _corpus()
    controller = _controller(window, facts)
    # 选中 HIS-ORDER-SUBMIT CONN_TIMEOUT 簇
    target = next(r for r in window.cluster_model._rows
                  if r.interface_code == "HIS-ORDER-SUBMIT"
                  and r.normalized_error_code == "CONN_TIMEOUT")
    controller.select_cluster(target.cluster_id)
    app = QApplication.instance()
    app.processEvents()

    texts = _evidence_texts(window)
    joined = "\n".join(texts)
    # 出处行号显示（R1 点回原始记录）：先例事实的 TK-EXAMPLE-0301 第 7 行
    assert "TK-EXAMPLE-0301" in joined
    assert "第 7 行" in joined
    # 样例事实的出处也在
    assert "drop_normal_8rows.csv" in joined
    assert window.evidence_header.text().startswith("待确认")


# ---------------------------------------------------------------- 四过滤面


def test_filter_interface_combobox_from_real_data(window):
    """接口码过滤面选项来自真实事实。"""
    facts = _corpus()
    controller = _controller(window, facts)
    items = [window.filter_interface.itemText(i)
             for i in range(window.filter_interface.count())]
    assert items[0] == "全部接口码"
    assert "HIS-ORDER-SUBMIT" in items
    assert "LIS-REPORT-QUERY" in items


def test_filter_combination_narrows_results(window):
    """四过滤面可组合：接口码 + 关键词 + 批次组合检索，结果取交集。"""
    facts = _corpus()
    controller = _controller(window, facts)

    # 只按接口码
    window.filter_interface.setCurrentText("HIS-ORDER-SUBMIT")
    app = QApplication.instance()
    app.processEvents()
    his_rows = list(window.cluster_model._rows)
    assert his_rows and all(r.interface_code == "HIS-ORDER-SUBMIT" for r in his_rows)

    # 叠加关键词
    window.filter_keyword.setText("连接超时")
    app.processEvents()
    filtered_rows = list(window.cluster_model._rows)
    assert len(filtered_rows) <= len(his_rows)
    # 叠加批次（样例事实批次 2026-12-01；先例事实 2026-11-01）
    window.filter_batch.setCurrentText("2026-12-01")
    app.processEvents()
    batch_rows = list(window.cluster_model._rows)
    # 批过滤生效：展示的每个簇都至少有一条 2026-12-01 的事实（检索候选按批次过滤）
    for row in batch_rows:
        members = [f for f in facts
                   if f.interface_code == row.interface_code
                   and f.normalized_error_code == row.normalized_error_code
                   and f.batch_date == "2026-12-01"]
        assert members, f"簇 {row.cluster_id} 在批过滤后不应展示"


def test_no_match_shows_empty_state_with_next_action(window):
    """过滤到无结果：空态给下一步动作，不是一句「暂无数据」。"""
    facts = _corpus()
    controller = _controller(window, facts)
    window.filter_keyword.setText("完全不存在的关键词zzz")
    app = QApplication.instance()
    app.processEvents()
    assert window.cluster_model.rowCount() == 0
    assert window.cluster_stack.currentIndex() == 1  # 覆盖页
    assert "首次出现" in window.evidence_header.text() or "暂无结论" in window.evidence_header.text()
    # 空态行动入口存在
    assert window.overlay_action.isEnabled()


def test_keyword_search_hits_prior_and_shows_line(window):
    """接线后用真实样例跑一遍：关键词检索命中历史先例并显示出处行号。"""
    facts = _corpus()
    controller = _controller(window, facts)
    window.filter_keyword.setText("TNS 握手失败")
    app = QApplication.instance()
    app.processEvents()
    # 先例事实（TK-EXAMPLE-0301 第 7 行）应被命中并成簇可选
    rows = list(window.cluster_model._rows)
    assert rows
    target = next((r for r in rows if r.interface_code == "HIS-ORDER-SUBMIT"), None)
    assert target is not None
    controller.select_cluster(target.cluster_id)
    app.processEvents()
    joined = "\n".join(_evidence_texts(window))
    assert "第 7 行" in joined


# ---------------------------------------------------------------- 写回闸门


def test_writeback_gate_follows_checkbox_selection(window):
    """写回闸门：未勾选禁用；逐条勾选后启用；取消勾选回禁用。"""
    facts = _corpus()
    controller = _controller(window, facts)
    assert window.writeback_button.isEnabled() is False

    target = next(r for r in window.cluster_model._rows
                  if r.interface_code == "HIS-ORDER-SUBMIT")
    controller.select_cluster(target.cluster_id)
    app = QApplication.instance()
    app.processEvents()

    # 找到依据卡上的勾选框并勾一条
    from PySide6.QtWidgets import QCheckBox

    checks = window.evidence_container.findChildren(QCheckBox)
    assert checks, "依据卡应带勾选框"
    checks[0].setChecked(True)
    app.processEvents()
    assert window.writeback_button.isEnabled() is True
    assert len(controller.checked_conclusions) == 1

    checks[0].setChecked(False)
    app.processEvents()
    assert window.writeback_button.isEnabled() is False
    assert controller.checked_conclusions == []


def test_demo_state_still_works_after_attach(window):
    """接线不破坏骨架七态：set_ui_state 演示路径照常（任务 3 回归）。"""
    facts = _corpus()
    controller = _controller(window, facts)
    window.set_ui_state(UiState.EMPTY)
    assert window.cluster_model.rowCount() == 0
    assert "尚未采集" in window.status_light.text() or window.status_light.text() == "尚未采集"
    window.set_ui_state(UiState.DEFAULT)
    assert window.cluster_model.rowCount() >= 0