"""任务 52：UI 状态打磨测试（加载骨架屏 / 焦点可见 / 三处动效 / reduced-motion）。

断言组对齐 task.json id 52 的 steps：加载态用骨架屏不用转圈、所有可操作元素
焦点可见、动效只在三处（按钮按下 1px / 面板进出 240ms / 视图切换 320ms）、
关闭动效后全部即时生效；另加三态离屏截图落 docs/screenshots/。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication  # noqa: E402

from ifh.storage.store import EvidenceStore  # noqa: E402
from ifh.ui.app import MainWindow, UiState  # noqa: E402
from ifh.ui.motion import animate_view_switch, default_plan  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCREENSHOT_DIR = PROJECT_ROOT / "docs" / "screenshots"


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


# ---------------------------------------------------------------- 加载骨架屏


def test_loading_uses_skeleton_not_spinner(window):
    """加载态用骨架屏（占位块），不用转圈 spinner。"""
    window.set_ui_state(UiState.LOADING)
    app = QApplication.instance()
    app.processEvents()

    from PySide6.QtWidgets import QFrame

    # 骨架屏可见且含占位块
    assert window.skeleton.isVisible() is True
    blocks = [b for b in window.skeleton.findChildren(QFrame)
              if b.objectName() == "skeletonBlock"]
    assert len(blocks) >= 3, "骨架屏应有至少三行占位块"
    # 加载进度条仍在（骨架测试回归），但骨架屏是主视觉
    assert window.loading_bar.isVisible() is True
    # 覆盖页就位
    assert window.cluster_stack.currentIndex() == 1
    assert "采集中" in window.overlay_title.text() or "采集中" in window.cluster_count_label.text()


def test_non_loading_hides_skeleton(window):
    """非加载态骨架屏收起（不常驻占位）。"""
    window.set_ui_state(UiState.DEFAULT)
    app = QApplication.instance()
    app.processEvents()
    assert window.skeleton.isVisible() is False


# ---------------------------------------------------------------- 焦点可见


def test_focus_visible_for_all_interactive_types(window):
    """所有可操作元素焦点可见：QSS 为各类控件都声明了 :focus 焦点环。"""
    qss = window.styleSheet()
    for widget_type in ("QPushButton", "QToolButton", "QLineEdit", "QTextEdit",
                        "QComboBox", "QCheckBox", "QRadioButton", "QSpinBox",
                        "QTableView", "QListView", "QTabBar::tab"):
        pattern = re.escape(widget_type) + r":focus"
        assert re.search(pattern, qss), f"{widget_type} 缺少 :focus 焦点环规则"
    # 焦点环用令牌色（模板层核对：theme.qss 用 {{color.state.focus_ring}}，非裸色值）
    template = (PROJECT_ROOT / "theme.qss").read_text(encoding="utf-8")
    assert "color.state.focus_ring" in template
    assert not re.search(r"#[0-9a-fA-F]{6}\b", template.split("QPushButton:focus")[1][:80]), \
        "焦点环规则不得用裸色值"


def test_motion_toggle_is_focusable(window):
    """「关闭动效」设置项本身可聚焦（键盘可达）。"""
    from PySide6.QtCore import Qt

    assert window.motion_toggle.objectName() == "motionToggle"
    assert window.motion_toggle.focusPolicy() != Qt.NoFocus


# ---------------------------------------------------------------- 三处动效


def test_motion_plan_has_three_places(window):
    """动效计划三处：control(按钮) / panel(面板) / view_switch(视图) 时长齐全。"""
    plan = window.motion_plan
    assert plan["control"] == 120
    assert plan["panel"] == 240
    assert plan["view_switch"] == 320


def test_button_press_motion_wired(window):
    """按钮按下 1px 动效已接到主操作与采集按钮。"""
    # attach_motion 后按下按钮会创建 1px 偏移动画对象（plan.control=120 > 0）
    window.writeback_button.pressed.emit()
    app = QApplication.instance()
    app.processEvents()
    assert hasattr(window.writeback_button, "_motion_anim"), \
        "按下应创建动效对象（control 时长 > 0）"
    window.writeback_button.released.emit()
    app.processEvents()
    # reduced 下按下不创建动画对象（时长 0 → 立即落终态）
    window.set_motion_reduced(True)
    window.writeback_button.pressed.emit()
    app.processEvents()
    assert window.motion_plan["control"] == 0
    window.set_motion_reduced(False)


def test_view_switch_motion_uses_plan(window):
    """视图切换走 320ms 动效：plan 时长驱动，reduced 时归 0 直接切换。"""
    stack = window.cluster_stack
    # 正常 plan：切换发起动画（不阻塞，setCurrentIndex 最终就位）
    window._animate_view_switch(0, 1)
    app = QApplication.instance()
    app.processEvents()
    assert stack.currentIndex() == 1
    # reduced plan：时长 0 → 直接切换无动画对象
    reduced = default_plan(reduced=True)
    assert reduced["view_switch"] == 0
    window._animate_view_switch(1, 0)  # 用窗口 plan（仍开启）
    app.processEvents()
    assert stack.currentIndex() == 0


def test_panel_motion_uses_plan(window):
    """面板进出 240ms：animate_panel 接窗口 plan。"""
    window.animate_evidence_panel(True)
    app = QApplication.instance()
    app.processEvents()
    assert window.evidence_scroll.isVisible() is True
    window.animate_evidence_panel(False)
    app.processEvents()
    # reduced 时立即显隐
    window.motion_plan = default_plan(reduced=True)
    window.animate_evidence_panel(True)
    assert window.evidence_scroll.isVisible() is True


# ---------------------------------------------------------------- reduced-motion 降级


def test_motion_reduced_zeroes_all_durations(window):
    """关闭动效：全部时长归 0（状态照常切换，只是不再有过渡动画）。"""
    window.set_motion_reduced(True)
    plan = window.motion_plan
    assert plan["control"] == 0
    assert plan["panel"] == 0
    assert plan["view_switch"] == 0
    assert window.motion_reduced is True
    # 视图切换在 reduced 下直接就位（无动画对象挂起）
    window._animate_view_switch(0, 1)
    app = QApplication.instance()
    app.processEvents()
    assert window.cluster_stack.currentIndex() == 1
    # 重新开启动效
    window.set_motion_reduced(False)
    assert window.motion_plan["panel"] == 240


def test_motion_reduced_persists_to_settings(window, tmp_path):
    """「关闭动效」设置项持久化到 settings 表（随库可查）。"""
    store = EvidenceStore(tmp_path / "evidence.db")
    store.migrate()
    window.set_motion_reduced(True, store=store)
    assert store.get_setting("motion_reduced") == "1"
    window.set_motion_reduced(False, store=store)
    assert store.get_setting("motion_reduced") == "0"
    store.close()


def test_motion_toggle_checkbox_drives_policy(window):
    """顶栏「关闭动效」复选框直接驱动动效策略。"""
    window.motion_toggle.setChecked(True)
    app = QApplication.instance()
    app.processEvents()
    assert window.motion_reduced is True
    assert window.motion_plan["panel"] == 0
    window.motion_toggle.setChecked(False)
    app.processEvents()
    assert window.motion_reduced is False
    assert window.motion_plan["panel"] == 240


# ---------------------------------------------------------------- 三态离屏截图


@pytest.mark.parametrize("state,name", [
    (UiState.LOADING, "04-loading"),
    (UiState.EMPTY, "02-empty"),
    (UiState.ERROR, "03-error"),
])
def test_polish_states_screenshot(app, state, name):
    """加载/空/错三态离屏截图落 docs/screenshots/（任务 14 截图采集的地基）。"""
    from PySide6.QtGui import QFont

    from ifh.ui.fonts import ensure_cjk_fonts, has_cjk_glyph
    from ifh.ui.theme import load_tokens, resolve_font_family, token_value

    win = MainWindow(mode="light", state=UiState.DEFAULT)
    win.resize(1440, 900)
    win.show()
    app.processEvents()
    # 注册系统 CJK 字体并设应用字体（离屏渲染兜底，避免中文豆腐块）
    ensure_cjk_fonts()
    ns = load_tokens("light")
    family = resolve_font_family(token_value(ns, "font.family.sans") or ["sans-serif"])
    if not has_cjk_glyph(family, "接口故障处置"):
        from PySide6.QtGui import QFontDatabase
        cjk = [f for f in QFontDatabase.families() if has_cjk_glyph(f, "接口故障处置")]
        family = cjk[0] if cjk else family
    app.setFont(QFont(family, 13))
    win.set_ui_state(state)
    app.processEvents()
    app.processEvents()

    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    path = SCREENSHOT_DIR / f"{name}.png"
    pixmap = win.grab()
    assert pixmap.save(str(path)), f"截图保存失败：{path}"
    assert path.stat().st_size > 1000, f"截图过小（可能空白）：{path}"
    win.close()
