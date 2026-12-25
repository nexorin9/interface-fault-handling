"""主窗口骨架的离屏渲染（真实运行截图，不是设计稿）。

用法：

    QT_QPA_PLATFORM=offscreen python3 scripts/render_ui_skeleton.py --out out/ui-skeleton

产出（每张都是真实 Qt 窗口离屏渲染）：

    out/ui-skeleton/01-main.png      主屏满数据（故障簇列表＝主角）
    out/ui-skeleton/02-empty.png    空态（给下一步动作）
    out/ui-skeleton/03-error.png    错态（错误码 + 重试入口）
    out/ui-skeleton/04-loading.png  加载态（进度条 + 采集中）
    out/ui-skeleton/05-states.png   交互态一览（悬停/按下/焦点/禁用）

若渲染出来是 Qt 默认皮（蓝底灰按钮、无圆角），说明令牌没接上——
这张图就是验收凭据。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtGui import QFont  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ifh.ui.app import MainWindow, UiState, build_main_window  # noqa: E402
from ifh.ui.icons import icon  # noqa: E402
from ifh.ui.theme import load_tokens, render_qss, resolve_font_family, token_value  # noqa: E402


def _apply_theme(app: QApplication, mode: str) -> None:
    ns = load_tokens(mode)
    app.setStyleSheet(render_qss(ns))
    family = resolve_font_family(token_value(ns, "font.family.sans") or ["sans-serif"])
    app.setFont(QFont(family, 13))


def _capture(widget: QWidget, target: Path) -> Path:
    widget.show()
    app = QApplication.instance()
    assert app is not None
    app.processEvents()
    target.parent.mkdir(parents=True, exist_ok=True)
    if not widget.grab().save(str(target)):
        raise RuntimeError(f"渲染失败：{target}")
    widget.close()
    return target


def render_states(mode: str, out_dir: Path) -> Path:
    """交互态一览：悬停 / 按下 / 焦点可见 / 禁用 四态并排。

    离屏渲染无法合成指针事件，所以悬停与按下用动态属性复刻同样的视觉处理
    （见 theme.qss「交互态镜像」段）；焦点可见与禁用用的是真实控件状态。
    """
    ns = load_tokens(mode)
    window = QWidget()
    window.setObjectName("cardHost")
    window.setStyleSheet(render_qss(ns))

    root = QVBoxLayout(window)
    root.setContentsMargins(24, 20, 24, 20)
    root.setSpacing(16)

    title = QLabel("交互态一览 · 悬停 / 按下 / 焦点可见 / 禁用")
    title.setObjectName("pageTitle")
    root.addWidget(title)

    caption = QLabel(
        "核查类产品真正被用的是这些态，不是默认态；少一态等于没做完。"
    )
    caption.setProperty("variant", "caption")
    caption.style().unpolish(caption)
    caption.style().polish(caption)
    root.addWidget(caption)

    variants = (
        ("默认", None),
        ("悬停", "hover"),
        ("按下", "pressed"),
        ("焦点可见", None),
        ("禁用", None),
    )
    row = QHBoxLayout()
    row.setSpacing(12)
    pressed_button = None
    focus_button = None
    for text, state in variants:
        button = QPushButton(f"  {text}")
        if state:
            button.setProperty("state", state)
        if text == "禁用":
            button.setEnabled(False)
            button.setToolTip("未勾选任何结论时写回按钮保持禁用")
        elif text == "焦点可见":
            focus_button = button
        elif text == "按下":
            pressed_button = button
        button.style().unpolish(button)
        button.style().polish(button)
        row.addWidget(button)
    row.addStretch(1)
    root.addLayout(row)

    field_row = QHBoxLayout()
    field_row.setSpacing(12)
    field = QLineEdit()
    field.setObjectName("filterKeyword")
    field.setPlaceholderText("焦点可见：Tab 到这里看焦点环")
    field.setMinimumWidth(280)
    field_row.addWidget(field)
    root.addLayout(field_row)

    loading_row = QHBoxLayout()
    loading_row.setSpacing(12)
    loading = QPushButton("  采集中…")
    loading.setProperty("state", "loading")
    loading.setEnabled(False)
    loading.style().unpolish(loading)
    loading.style().polish(loading)
    loading_row.addWidget(loading)

    for text, variant in (
        ("已采到", "badgeSuccess"),
        ("待确认", "badgeWarning"),
        ("采集中断", "badgeDanger"),
        ("无先例", "badgeInfo"),
    ):
        badge = QLabel(text)
        badge.setProperty("variant", variant)
        badge.style().unpolish(badge)
        badge.style().polish(badge)
        loading_row.addWidget(badge)
    loading_row.addStretch(1)
    root.addLayout(loading_row)

    window.resize(960, 380)
    window.show()
    app = QApplication.instance()
    assert app is not None
    app.processEvents()
    # 焦点可见用真实焦点（不是动态属性复刻）；按下态按基线要求位移 1px
    if focus_button is not None:
        focus_button.setFocus()
    if pressed_button is not None:
        pressed_button.move(pressed_button.pos() + QPoint(0, 1))
    app.processEvents()

    target = out_dir / "05-states.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not window.grab().save(str(target)):
        raise RuntimeError(f"渲染失败：{target}")
    window.close()
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="渲染主窗口骨架（真实运行，非设计稿）")
    parser.add_argument("--out", default=str(PROJECT_ROOT / "out" / "ui-skeleton"))
    parser.add_argument("--mode", default="light", choices=("light", "dark"))
    args = parser.parse_args(argv)

    app = QApplication.instance() or QApplication(sys.argv[:1])
    _apply_theme(app, args.mode)
    out_dir = Path(args.out)

    shots = (
        ("01-main.png", UiState.DEFAULT),
        ("02-empty.png", UiState.EMPTY),
        ("03-error.png", UiState.ERROR),
        ("04-loading.png", UiState.LOADING),
    )
    written = []
    for filename, state in shots:
        window: MainWindow = build_main_window(mode=args.mode, state=state)
        window.resize(1440, 900)
        written.append(_capture(window, out_dir / filename))

    written.append(render_states(args.mode, out_dir))

    for path in written:
        print(f"已渲染：{path}（{path.stat().st_size} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
