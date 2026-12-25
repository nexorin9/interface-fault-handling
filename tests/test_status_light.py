"""任务 51：状态灯三态与降级黄条测试。

断言组对齐 task.json id 51 的 steps：三态文案、凭据失效分支、降级黄条各有
断言；另加采集中断含原因与重试入口、中断禁显「首次出现」、写回闸门联动。
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication  # noqa: E402

from ifh.models import CollectState  # noqa: E402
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


@pytest.fixture()
def controller(window):
    from ifh.adapters.file_drop import FileDropAdapter
    from ifh.models import FaultFact

    result = FileDropAdapter(SAMPLE_CSV).collect_detail()
    facts = [FaultFact.from_event(f"fact-{i}", event, summary=event.error_text)
             for i, event in enumerate(result.events)]
    ctrl = WorkbenchController(window, facts=facts)
    window.attach_controller(ctrl)
    return ctrl


def _evidence_text(window) -> str:
    from PySide6.QtWidgets import QLabel

    return "\n".join(c.text() for c in window.evidence_container.findChildren(QLabel))


# ---------------------------------------------------------------- 三态文案


def test_three_states_wording_and_variants(window, controller):
    """三态：已采到 / 采集中断（含原因）/ 尚未采集，徽标语义色随态切换。"""
    # 已采到
    controller.set_collect_state(CollectState.COLLECTED.value)
    assert window.status_light.text() == "已采到"
    assert window.status_light.property("variant") == "badgeSuccess"
    assert window.batch_state_badge.text() == "已采到"

    # 采集中断（含原因）
    controller.set_collect_state(CollectState.INTERRUPTED.value,
                                 reason="COLLECT_TIMEOUT 视图连接超时")
    assert window.status_light.text() == "采集中断"
    assert window.status_light.property("variant") == "badgeDanger"
    assert "COLLECT_TIMEOUT" in window.status_light.toolTip()
    assert "视图连接超时" in window.status_light.toolTip()

    # 尚未采集
    controller.set_collect_state(CollectState.NOT_COLLECTED.value)
    assert window.status_light.text() == "尚未采集"
    assert window.status_light.property("variant") == "badgeInfo"
    assert window.status_light.toolTip() == ""


def test_interrupted_state_has_retry_entry(window, controller):
    """采集中断含重试入口：顶栏「立即采集」按钮 tooltip 变为「重试采集：原因」且可用。"""
    controller.set_collect_state(CollectState.INTERRUPTED.value,
                                 reason="ESB_DB_DSN 未配置")
    assert window.collect_button.isEnabled() is True
    assert "重试采集" in window.collect_button.toolTip()
    assert "ESB_DB_DSN" in window.collect_button.toolTip()

    # 恢复已采到后 tooltip 回到缺省
    controller.set_collect_state(CollectState.COLLECTED.value)
    assert window.collect_button.toolTip() == "从投递目录采集当日错误流水"


def test_credential_invalid_reports_invalid_not_no_history(window, controller):
    """凭据失效报「凭据无效」而非「无历史」（R8）。"""
    controller.set_collect_state(CollectState.INTERRUPTED.value,
                                 reason="AUTH_INVALID_CREDENTIAL ITSM 凭据无效")
    assert window.status_light.text() == "凭据无效"
    assert "无历史" not in window.status_light.text()
    assert "凭据无效" in window.status_light.toolTip() or "AUTH" in window.status_light.toolTip()
    # 批次徽标同步
    assert window.batch_state_badge.text() == "凭据无效"


def test_interrupted_hides_first_seen_claim(window, controller):
    """采集中断时依据卡禁显「首次出现」→「本次未采全，无法判断是不是首次出现」。"""
    controller.set_collect_state(CollectState.INTERRUPTED.value, reason="采集超时")
    text = _evidence_text(window)
    assert "本次未采全" in text
    assert "无法判断是不是首次出现" in text
    # 「首次出现 · 无先例」的断言文案不得出现
    assert "首次出现 · 无先例" not in text


# ---------------------------------------------------------------- 降级黄条


def test_degraded_banner_and_writeback_disabled(window, controller):
    """模型不可达：顶部黄条明示「已降级为精确错误码匹配」+ 写回禁用并说明原因。"""
    from PySide6.QtWidgets import QLabel

    assert window.degraded_banner.isVisible() is False

    controller.set_degraded(True, reason="模型服务不可达（MODEL_UNREACHABLE）")
    QApplication.instance().processEvents()
    assert window.degraded_banner.isVisible() is True
    banner_text = "\n".join(c.text() for c in window.degraded_banner.findChildren(QLabel))
    assert "降级" in banner_text
    assert "精确错误码匹配" in banner_text
    # 写回禁用 + 原因
    assert window.writeback_button.isEnabled() is False
    assert "模型" in window.writeback_button.toolTip() or "降级" in window.writeback_button.toolTip()

    # 请求写回被拒（降级口径）
    outcome = controller.request_writeback()
    assert outcome["ok"] is False
    assert outcome["error_code"] == "WRITEBACK_DEGRADED"


def test_degraded_off_restores_gate_by_selection(window, controller):
    """取消降级：黄条收起，写回闸门按勾选状态恢复。"""
    controller.set_degraded(True, reason="x")
    controller.set_degraded(False)
    QApplication.instance().processEvents()
    assert window.degraded_banner.isVisible() is False
    # 未勾选 → 仍禁用（闸门按勾选）
    assert window.writeback_button.isEnabled() is False
    assert "未勾选" in window.writeback_button.toolTip()


def test_writeback_gate_reason_mentions_degradation(window, controller):
    """降级时写回禁用原因明示降级（不是「未勾选」）。"""
    controller.set_degraded(True, reason="模型限流（MODEL_RATE_LIMITED）")
    assert "限流" in window.writeback_button.toolTip() or "模型" in window.writeback_button.toolTip()


# ---------------------------------------------------------------- 骨架回归


def test_skeleton_state_machine_still_works(window):
    """骨架 set_ui_state 的三态灯文案与控制器接线互不干扰（任务 3 回归）。"""
    window.set_ui_state(UiState.ERROR)
    assert window.status_light.text() in ("采集中断", "凭据无效")
    assert window.error_banner.isVisible() is True
    window.set_ui_state(UiState.DEFAULT)
    assert window.status_light.text() == "已采到"
    assert window.error_banner.isVisible() is False