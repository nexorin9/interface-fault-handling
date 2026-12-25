"""任务 50：依据卡展开面板与点回原始记录测试。

断言组对齐 task.json id 50 的 steps：展开面板字段齐全（结论/处置人/时间/回执号/
出处行号/置信度/是否复发）、「点回原始记录」预览（脱敏）、「该类错误本月出现 N 次」
提示、键盘 Up/Down 切换结论、Esc 收起面板。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import List

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel, QScrollBar  # noqa: E402

from ifh.engine.evidence import lookup_source_line  # noqa: E402
from ifh.models import EvidenceCard, FaultFact  # noqa: E402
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


def _facts() -> List[FaultFact]:
    """同簇多条事实：复发提示与键盘导航都有素材。"""
    from ifh.adapters.file_drop import FileDropAdapter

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
        summary="上次补了中间件到 HIS 的网络白名单后解决",
        handled_by="E2002",
    ))
    return facts


def _select_his_conn_cluster(window) -> WorkbenchController:
    controller = WorkbenchController(window, facts=_facts())
    window.attach_controller(controller)
    target = next(r for r in window.cluster_model._rows
                  if r.interface_code == "HIS-ORDER-SUBMIT"
                  and r.normalized_error_code == "CONN_TIMEOUT")
    controller.select_cluster(target.cluster_id)
    QApplication.instance().processEvents()
    return controller


def _evidence_labels(window) -> List[str]:
    return [c.text() for c in window.evidence_container.findChildren(QLabel)]


# ---------------------------------------------------------------- 展开面板字段


def test_panel_fields_complete(window):
    """展开面板字段齐全：结论/处置人/时间/回执号/出处行号/置信度/是否复发。"""
    _select_his_conn_cluster(window)
    texts = _evidence_labels(window)
    joined = "\n".join(texts)
    # 出处行号（R1）
    assert "出处" in joined and "第" in joined and "行" in joined
    assert "drop_normal_8rows.csv" in joined
    # 处置人 + 时间
    assert "E1001" in joined or "工号-待登记" in joined
    assert "2026-" in joined
    # 回执号 + 置信度 + 复发
    assert "回执号" in joined or "无回执号" in joined
    assert "置信度" in joined
    assert "复发" in joined
    # 结论正文存在
    assert any(len(t) > 5 for t in texts)


def test_recurrence_span_hint(window):
    """复发次数与时间跨度提示：「该类错误 … 出现 N 次」。"""
    _select_his_conn_cluster(window)
    joined = "\n".join(_evidence_labels(window))
    assert "该类错误" in joined
    assert "出现" in joined
    # HIS CONN_TIMEOUT 簇跨 2026-11 与 2026-12 → 累计口径带区间
    assert "累计出现" in joined or "本月" in joined or "当天" in joined


def test_single_day_recurrence_hint_wording():
    """同日复发的提示口径：「该类错误 <日期> 当天出现 N 次」。"""
    from ifh.ui.controller import WorkbenchController

    hint = WorkbenchController._recurrence_span_hint(EvidenceCard(
        card_id="c", interface_code="X", normalized_error_code="Y", summary="s",
        recurrence_count=3, first_seen_at="2026-12-20T08:00:00+08:00",
        last_seen_at="2026-12-20T18:00:00+08:00",
    ))
    assert hint == "该类错误 2026-12-20 当天出现 3 次"


# ---------------------------------------------------------------- 点回原始记录


def test_open_source_button_shows_redacted_preview(window, tmp_path):
    """「点回原始记录」打开源文件定位到 source_line，预览脱敏。"""
    # 造一个含手机号的源文件，事实指向第 2 行
    src_dir = tmp_path / "srcs"
    src_dir.mkdir()
    content = (
        "日志时间,接口编码,错误码,错误描述,请求报文\r\n"
        "2026-12-20T08:00:00+08:00,HIS-ORDER-SUBMIT,ORA-12154,"
        "联系 13812345678 处理连接超时,\"{\"\"order_type\"\":\"\"OUTPATIENT\"\"}\"\r\n"
    )
    (src_dir / "jump.csv").write_bytes(content.encode("utf-8"))

    fact = FaultFact(
        fact_id="f-jump", event_time="2026-12-20T08:00:00+08:00",
        ingest_time="2026-12-20T08:05:00+08:00", interface_code="HIS-ORDER-SUBMIT",
        caller_system="HIS", raw_error_code="ORA-12154", normalized_error_code="CONN_TIMEOUT",
        error_text="连接超时", payload_digest="d" * 16, payload_shape="order_type",
        source_ref="jump.csv", source_line=2, batch_date="2026-12-20",
        source_kind="file_drop", summary="连接超时", handled_by="E1",
    )
    controller = WorkbenchController(window, facts=[fact])
    controller.source_search_dirs = [src_dir]
    window.attach_controller(controller)
    controller.select_cluster("cluster-HIS-ORDER-SUBMIT-CONN_TIMEOUT")
    QApplication.instance().processEvents()

    # 点回按钮存在且可点（按出处文件定位控制器渲染的按钮——骨架演示卡也有同名按钮）
    from PySide6.QtWidgets import QPushButton

    buttons = [b for b in window.evidence_container.findChildren(QPushButton)
               if b.objectName() == "openSourceButton" and "jump.csv" in b.toolTip()]
    assert len(buttons) == 1, "依据卡应带指向 jump.csv 的「点回原始记录」按钮"
    buttons[0].click()
    QApplication.instance().processEvents()

    preview = window.source_preview_label
    assert preview.isVisible()
    text = preview.text()
    assert "jump.csv" in text and "第 2 行" in text
    assert "13812345678" not in text, "预览必须脱敏"
    assert "[手机号已脱敏]" in text
    assert "ORA-12154" in text


def test_open_source_failure_shows_explicit_degradation(window, tmp_path):
    """出处失效（文件被删）：点回时显式降级显示失效原因，不装看得见。"""
    fact = FaultFact(
        fact_id="f-gone", event_time="2026-12-20T08:00:00+08:00",
        ingest_time="2026-12-20T08:05:00+08:00", interface_code="HIS-ORDER-SUBMIT",
        caller_system="HIS", raw_error_code="ORA-12154", normalized_error_code="CONN_TIMEOUT",
        error_text="连接超时", payload_digest="e" * 16, payload_shape="",
        source_ref="deleted.csv", source_line=2, batch_date="2026-12-20",
        source_kind="file_drop", summary="连接超时", handled_by="E1",
    )
    controller = WorkbenchController(window, facts=[fact])
    controller.source_search_dirs = [tmp_path]  # 目录里没有 deleted.csv
    window.attach_controller(controller)
    controller.select_cluster("cluster-HIS-ORDER-SUBMIT-CONN_TIMEOUT")
    QApplication.instance().processEvents()

    from PySide6.QtWidgets import QPushButton

    buttons = [b for b in window.evidence_container.findChildren(QPushButton)
               if b.objectName() == "openSourceButton" and "deleted.csv" in b.toolTip()]
    assert len(buttons) == 1, "依据卡应带指向 deleted.csv 的「点回原始记录」按钮"
    buttons[0].click()
    QApplication.instance().processEvents()
    text = window.source_preview_label.text()
    assert "出处失效" in text
    assert "SOURCE_FILE_NOT_FOUND" in text


# ---------------------------------------------------------------- 键盘导航


def test_keyboard_arrow_navigates_conclusions(window):
    """键盘 Up/Down 切换结论：游标移动、选中帧上焦点环、越界钳制。"""
    controller = _select_his_conn_cluster(window)
    frames = controller.conclusion_frames
    assert len(frames) >= 2, "HIS CONN_TIMEOUT 簇应有多条结论可导航"

    # 初始选中第一条
    assert controller.conclusion_cursor == 0
    assert frames[0][0].property("conclusionSelected") is True

    # Down 移动
    conclusion = controller.move_conclusion_selection(1)
    assert controller.conclusion_cursor == 1
    assert frames[1][0].property("conclusionSelected") is True
    assert frames[0][0].property("conclusionSelected") is False

    # Up 回到第一条；越界钳制不绕回
    controller.move_conclusion_selection(-1)
    assert controller.conclusion_cursor == 0
    controller.move_conclusion_selection(-1)
    assert controller.conclusion_cursor == 0, "越界钳制在首条"
    for _ in range(len(frames) + 3):
        controller.move_conclusion_selection(1)
    assert controller.conclusion_cursor == len(frames) - 1, "越界钳制在末条"


def test_qtest_key_events_on_evidence_scroll(window):
    """真实键盘事件路径：QTest 发 Up/Down/Esc 到依据卡区域生效。"""
    controller = _select_his_conn_cluster(window)
    scroll = window.evidence_scroll
    scroll.setFocus()
    QApplication.instance().processEvents()
    assert scroll.hasFocus()

    QTest.keyClick(scroll, Qt.Key_Down)
    QApplication.instance().processEvents()
    assert controller.conclusion_cursor == 1

    QTest.keyClick(scroll, Qt.Key_Up)
    QApplication.instance().processEvents()
    assert controller.conclusion_cursor == 0

    # Esc 收起面板：选中与勾选清空，回到引导文案
    QTest.keyClick(scroll, Qt.Key_Escape)
    QApplication.instance().processEvents()
    assert controller.conclusion_cursor == -1
    assert controller.selected_cluster_id == ""
    assert controller.checked_conclusions == []
    assert window.source_preview_label.isVisible() is False
    texts = _evidence_labels(window)
    assert any("故障簇" in t for t in texts)


def test_collapse_via_shortcut_resets_writeback_gate(window):
    """Esc 收起后写回闸门回禁用（勾选已清空）。"""
    controller = _select_his_conn_cluster(window)
    from PySide6.QtWidgets import QCheckBox

    checks = window.evidence_container.findChildren(QCheckBox)
    checks[0].setChecked(True)
    QApplication.instance().processEvents()
    assert window.writeback_button.isEnabled() is True

    window._collapse_evidence()
    QApplication.instance().processEvents()
    assert window.writeback_button.isEnabled() is False
