"""主窗口骨架自检：三栏、七态、令牌生效、图标合规。

依据：`uis/UI_BASELINE.md`
- 第一条 令牌先行 —— 样式表走令牌，界面代码里不出现裸色值；
- 第二条 一屏一个主角 —— 主角是故障簇列表，每屏只允许一个 primary；
- 第三条 七态齐备 —— 默认 / 悬停 / 按下 / 焦点可见 / 禁用 / 加载 / 空与错，
  每一态都要能单独触发并被截出来核对；
- 第五节 表格用 QAbstractTableModel、数值列等宽对齐；
- 第八节 图标用 SVG，不用 emoji。
"""

from __future__ import annotations

import importlib.util
import os
import re
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QAbstractTableModel, Qt  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QFrame,
    QPushButton,
    QTableView,
    QTableWidget,
)

from ifh.ui import demo_data as demo  # noqa: E402
from ifh.ui.app import (  # noqa: E402
    CLUSTER_COLUMNS,
    ClusterTableModel,
    MainWindow,
    UiState,
    build_main_window,
)
from ifh.ui.icons import IconError, available_icons, icon, icon_path, resolve_color  # noqa: E402
from ifh.ui.theme import load_tokens, render_qss, token_value  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ICON_DIR = PROJECT_ROOT / "resources" / "icons"
HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]"
)


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    yield instance


@pytest.fixture()
def window(app):
    win = build_main_window(mode="light", state=UiState.DEFAULT)
    # 离屏环境下也要 show()：焦点与可见性只有窗口可见后才成立
    win.resize(1440, 900)
    win.show()
    app.processEvents()
    yield win
    win.close()


# --------------------------------------------------------------- 令牌与样式


def test_stylesheet_comes_from_tokens_not_qt_default(window):
    """样式表必须是令牌渲染出来的，不是 Qt 默认皮。"""
    sheet = window.styleSheet()
    assert len(sheet) > 3000
    assert "{{" not in sheet
    ns = load_tokens("light")
    assert token_value(ns, "color.bg.canvas") in sheet
    assert token_value(ns, "color.primary.strong") in sheet


@pytest.mark.parametrize(
    "module",
    ["src/ifh/ui/app.py", "src/ifh/ui/icons.py", "src/ifh/ui/demo_data.py"],
)
def test_ui_modules_have_no_bare_color_literals(module):
    """基线第一条：界面代码里不出现裸色值，颜色只从令牌来。"""
    text = (PROJECT_ROOT / module).read_text(encoding="utf-8")
    assert not HEX_RE.search(text), f"{module} 里有裸色值：{HEX_RE.findall(text)}"


def test_both_modes_render(window):
    for mode in ("light", "dark"):
        sheet = render_qss(load_tokens(mode))
        assert "{{" not in sheet


# ------------------------------------------------------------------- 三栏


def test_window_has_three_columns(window):
    """左栏采集批次 + 状态灯、中栏故障簇表、右栏依据卡。"""
    splitter = window.splitter
    assert splitter.count() == 3
    left, center, right = [splitter.widget(i) for i in range(3)]
    assert left.objectName() == "card"
    assert center.objectName() == "card"
    assert right.objectName() == "card"

    assert window.batch_list.objectName() == "batchList"
    assert window.batch_state_badge.text() == "已采到"
    assert window.cluster_table.objectName() == "clusterTable"
    assert window.writeback_button.objectName() == "writebackButton"


def test_center_column_is_the_protagonist(window):
    """主角是故障簇列表：中栏占的宽度最大，左右两栏都是配角。"""
    sizes = window.splitter.sizes()
    assert len(sizes) == 3
    assert sizes[1] == max(sizes), f"中栏不是最宽：{sizes}"
    assert sizes[1] > sizes[2] > sizes[0], f"三栏权重不是 中 > 右 > 左：{sizes}"


def test_cluster_table_uses_abstract_model(window):
    """基线第八节第 3 条：QTableView + QAbstractTableModel，不用 QTableWidget。"""
    assert isinstance(window.cluster_table, QTableView)
    assert not isinstance(window.cluster_table, QTableWidget)
    assert isinstance(window.cluster_model, QAbstractTableModel)
    assert window.cluster_model.rowCount() == len(demo.DEMO_CLUSTERS)


def test_numeric_column_is_right_aligned_and_monospaced(window):
    """数值列（复发次数）右对齐 + 等宽数字（Qt 侧等价 tabular-nums）。"""
    model = window.cluster_model
    index = model.index(0, 3)
    alignment = model.data(index, Qt.TextAlignmentRole)
    assert alignment is not None
    assert int(alignment) & int(Qt.AlignRight)
    font = model.data(index, Qt.FontRole)
    assert font is not None
    assert font.fixedPitch() is True
    # 非数值列左对齐，别整张表都贴右
    name_alignment = model.data(model.index(0, 0), Qt.TextAlignmentRole)
    assert int(name_alignment) & int(Qt.AlignLeft)


def test_only_one_primary_button_per_screen(window):
    """一屏一个主角：每屏只允许一个 primary 按钮。"""
    primaries = [
        button
        for button in window.findChildren(QPushButton)
        if button.property("variant") == "primary"
    ]
    assert len(primaries) == 1
    assert primaries[0] is window.writeback_button


def test_writeback_is_disabled_until_human_confirms(window):
    """写回按钮在人工逐条勾选前禁用——模型与程序都不得自动推进。"""
    assert window.writeback_button.isEnabled() is False
    assert window.writeback_button.toolTip()


def test_initial_focus_is_on_the_protagonist(window):
    window.activateWindow()
    app = QApplication.instance()
    assert app is not None
    app.processEvents()
    assert window.cluster_table.hasFocus()


# ------------------------------------------------------------------ 七态


@pytest.mark.parametrize(
    "state",
    [
        UiState.DEFAULT,
        UiState.HOVER,
        UiState.PRESSED,
        UiState.FOCUS,
        UiState.DISABLED,
        UiState.LOADING,
        UiState.EMPTY,
        UiState.ERROR,
    ],
)
def test_every_state_can_be_triggered_individually(window, state):
    """七态每一态都能单独触发，且状态确实落到界面上。"""
    window.set_ui_state(state)
    assert window.state is state
    assert window.cluster_model.rowCount() >= 0
    assert window.cluster_count_label.text()


def test_default_state_shows_demo_clusters_and_evidence(window):
    window.set_ui_state(UiState.DEFAULT)
    assert window.cluster_model.rowCount() == len(demo.DEMO_CLUSTERS)
    assert window.cluster_stack.currentIndex() == 0
    assert window.evidence_header.text() == "待确认 3 条"


def test_hover_state_marks_the_button(window):
    window.set_ui_state(UiState.HOVER)
    assert window.writeback_button.property("state") == "hover"


def test_pressed_state_marks_the_button(window):
    window.set_ui_state(UiState.PRESSED)
    assert window.writeback_button.property("state") == "pressed"


def test_focus_state_moves_focus_to_the_search_field(window):
    window.set_ui_state(UiState.FOCUS)
    assert window.filter_keyword.hasFocus()


def test_disabled_state_keeps_writeback_disabled(window):
    window.set_ui_state(UiState.DISABLED)
    assert window.writeback_button.isEnabled() is False
    assert "禁用" in window.writeback_button.toolTip()


def test_loading_state_shows_progress_and_clears_the_table(window):
    window.set_ui_state(UiState.LOADING)
    assert window.loading_bar.isVisibleTo(window) or window.loading_bar.isVisible()
    assert window.cluster_model.rowCount() == 0
    assert window.cluster_stack.currentIndex() == 1
    assert window.status_light.text() == "采集中"


def test_empty_state_gives_next_action(window):
    """空态不能只写「暂无数据」，必须给下一步动作。"""
    window.set_ui_state(UiState.EMPTY)
    assert window.cluster_stack.currentIndex() == 1
    text = window.overlay_title.text() + window.overlay_action.text()
    assert "投递目录" in text or "采集" in text
    assert "暂无数据" not in text


def test_error_state_shows_error_code_and_retry_entry(window):
    window.set_ui_state(UiState.ERROR)
    assert window.error_banner.isVisible()
    banner_text = " ".join(
        label.text() for label in window.error_banner.findChildren(type(window.overlay_title))
    )
    assert demo.ERROR_STATE_CODE in banner_text
    assert window.retry_button.isVisibleTo(window) or window.retry_button.isVisible()


def test_interrupted_collection_never_claims_first_occurrence(window):
    """R8：采集中断时禁止说「首次出现 · 无先例」——没采全不等于没发生过。"""
    for state in (UiState.ERROR, UiState.EMPTY, UiState.LOADING):
        window.set_ui_state(state)
        visible = " ".join(
            [
                window.overlay_title.text(),
                window.overlay_action.text(),
                window.evidence_header.text(),
                window.cluster_summary.text(),
            ]
        )
        assert "首次出现" not in visible, f"{state} 态出现了「首次出现」文案"


def test_evidence_conclusions_carry_source_reference(window):
    """R1：依据卡每条结论必须带出处行号。"""
    window.set_ui_state(UiState.DEFAULT)
    from PySide6.QtWidgets import QLabel

    texts = [label.text() for label in window.evidence_container.findChildren(QLabel)]
    joined = " ".join(texts)
    assert "第 42 行" in joined
    assert "esb_error_2026-10.csv" in joined


def test_demo_data_carries_no_patient_identifiers():
    """演示数据不得含患者可识别明细。"""
    blob = repr(demo.DEMO_BATCHES) + repr(demo.DEMO_CLUSTERS) + repr(demo.DEMO_CONCLUSIONS)
    for marker in ("住院号", "身份证", "处方号", "手机号"):
        assert marker not in blob


# ------------------------------------------------------------------ 图标


def test_icons_exist_as_lucide_svg_files():
    names = available_icons()
    assert len(names) >= 12
    for name in names:
        path = icon_path(name)
        text = path.read_text(encoding="utf-8")
        assert text.lstrip().startswith("<svg")
        assert 'viewBox="0 0 24 24"' in text
        assert "currentColor" in text


def test_ui_code_has_no_emoji(app):
    """emoji 当图标是「像 demo」的最强信号，机检会拦。"""
    for module in ("src/ifh/ui/app.py", "src/ifh/ui/icons.py", "scripts/render_ui_skeleton.py"):
        text = (PROJECT_ROOT / module).read_text(encoding="utf-8")
        assert not EMOJI_RE.search(text), f"{module} 里有 emoji"


def test_icon_color_is_resolved_from_tokens(app):
    """图标颜色来自令牌，代码里不写死。"""
    ns = load_tokens("light")
    assert resolve_color("color.text.secondary") == token_value(ns, "color.text.secondary")
    assert icon("search", color_token="color.semantic.danger") is not None


def test_missing_icon_raises_instead_of_blank_square(app):
    with pytest.raises(IconError):
        icon("no-such-icon")


# ------------------------------------------------------------- 离屏渲染


def _render_module():
    path = PROJECT_ROOT / "scripts" / "render_ui_skeleton.py"
    spec = importlib.util.spec_from_file_location("render_ui_skeleton", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_offscreen_render_produces_four_screens(tmp_path, app):
    """骨架阶段的证据：主屏 / 空态 / 错态 / 加载态四张真实运行截图。

    「渲染出了内容」用像素多样性断言，不用文件字节数：PNG 对扁平色块的
    压缩率随 Qt 版本 / DPI / 字体环境波动，同一张有效截图在不同机器上可以
    差出数倍字节数（05-states.png 在部分环境下约 5 KB 但内容完整）。
    空白页的特征是颜色种类极少，这里逐张采样断言。
    """
    module = _render_module()
    module.main(["--out", str(tmp_path)])
    from PySide6.QtGui import QImage

    for name in ("01-main.png", "02-empty.png", "03-error.png", "04-loading.png", "05-states.png"):
        target = tmp_path / name
        assert target.is_file(), f"缺 {name}"
        assert target.stat().st_size > 1_000, f"{name} 太小，可能没渲染出内容"
        image = QImage(str(target))
        assert not image.isNull(), f"{name} 不是合法图片"
        colors = {
            image.pixelColor(x, y).name()
            for x in range(0, image.width(), 20)
            for y in range(0, image.height(), 20)
        }
        assert len(colors) > 5, f"{name} 几乎是空白，界面没真正渲染出来（采样颜色 {len(colors)} 种）"


def test_offscreen_render_is_not_blank(tmp_path, app):
    """截图不能是空白页：像素颜色必须有多于一种。"""
    module = _render_module()
    module.main(["--out", str(tmp_path)])
    from PySide6.QtGui import QImage

    image = QImage(str(tmp_path / "01-main.png"))
    colors = {image.pixelColor(x, y).name() for x in range(0, image.width(), 40)
              for y in range(0, image.height(), 40)}
    assert len(colors) > 5, "截图几乎是空白，界面没真正渲染出来"
