"""令牌层实测渲染：把 tokens.json + theme.qss 渲染成可核对的样张。

这个脚本不是主界面（主界面骨架由任务 3 起承接），它回答的是一个具体问题：
**令牌到底生效了没有**——离屏渲染出来的控件如果还是 Qt 默认皮（蓝底灰按钮、
系统风表格），说明样式表没被应用；渲染出令牌里的主色、圆角、字号与七态，
才说明令牌层是真的接上了。

用法：

    QT_QPA_PLATFORM=offscreen python3 scripts/render_theme_gallery.py --out docs/screenshots

产出（真实运行渲染，非设计稿）：

    docs/screenshots/theme-gallery-light.png
    docs/screenshots/theme-gallery-dark.png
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

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QFont, QStandardItem, QStandardItemModel  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from ifh.ui.theme import load_tokens, render_qss, resolve_font_family  # noqa: E402
from ifh.ui.fonts import ensure_cjk_fonts  # noqa: E402

BADGES = (
    ("已采到", "badgeSuccess"),
    ("待确认", "badgeWarning"),
    ("采集中断", "badgeDanger"),
    ("无先例", "badgeInfo"),
)


def _label(text: str, variant: str = "") -> QLabel:
    label = QLabel(text)
    if variant:
        label.setProperty("variant", variant)
        label.style().unpolish(label)
        label.style().polish(label)
    return label


def _frame(object_name: str) -> QFrame:
    frame = QFrame()
    frame.setObjectName(object_name)
    return frame


def _buttons() -> QWidget:
    host = QWidget()
    row = QHBoxLayout(host)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(8)

    primary = QPushButton("确认写回 ITSM")
    primary.setProperty("variant", "primary")
    primary.setEnabled(True)

    ghost = QPushButton("查看原始记录")
    ghost.setProperty("variant", "ghost")

    danger = QPushButton("推翻结论")
    danger.setProperty("variant", "danger")

    disabled = QPushButton("写回（已禁用）")
    disabled.setEnabled(False)

    loading = QPushButton("采集中…")
    loading.setProperty("state", "loading")
    loading.setEnabled(False)

    for button in (primary, ghost, danger, disabled, loading):
        button.style().unpolish(button)
        button.style().polish(button)
        row.addWidget(button)
    row.addStretch(1)
    return host


def _table() -> QTableView:
    model = QStandardItemModel(3, 4)
    headers = ("故障簇", "接口码", "复发次数", "归一错误码")
    model.setHorizontalHeaderLabels(list(headers))
    rows = [
        ("订单提交超时", "HIS-ORDER-SUBMIT", 3, "CONN_TIMEOUT"),
        ("报告回传缺字段", "LIS-REPORT-PUSH", 1, "FIELD_MISSING"),
        ("医保目录未接入", "INS-CATALOG-SYNC", 12, "UNKNOWN_VENDOR"),
    ]
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            item = QStandardItem(str(value))
            if c in (2, 3):
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                font = QFont()
                font.setStyleHint(QFont.Monospace)
                font.setFixedPitch(True)
                item.setFont(font)
            model.setItem(r, c, item)

    view = QTableView()
    view.setModel(model)
    view.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
    view.setMinimumHeight(150)
    return view


def _state_panels() -> QWidget:
    host = QWidget()
    layout = QVBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)

    badges = QWidget()
    badge_row = QHBoxLayout(badges)
    badge_row.setContentsMargins(0, 0, 0, 0)
    badge_row.setSpacing(8)
    for text, variant in BADGES:
        badge_row.addWidget(_label(text, variant))
    badge_row.addStretch(1)
    layout.addWidget(badges)

    empty = _label(
        "今天还没有错误流水 · 投递目录：/var/esb/esb-inbox/　→　先跑一次采集",
        "empty",
    )
    layout.addWidget(empty)

    degraded = _frame("degradedBanner")
    degraded_layout = QHBoxLayout(degraded)
    degraded_layout.setContentsMargins(12, 8, 12, 8)
    degraded_layout.addWidget(_label("模型不可达，已降级为精确错误码匹配 · 写回已禁用"))
    layout.addWidget(degraded)

    error = _frame("errorBanner")
    error_layout = QHBoxLayout(error)
    error_layout.setContentsMargins(12, 8, 12, 8)
    error_layout.addWidget(
        _label("采集失败：ESB 视图连接超时（30s）· 本轮 0 条 ≠ 今天没有故障", "error")
    )
    layout.addWidget(error)
    return host


def build_window(mode: str) -> QWidget:
    ns = load_tokens(mode)
    app = QApplication.instance()
    assert app is not None

    # 离屏渲染兜底：注册系统 CJK 字体（否则中文渲染成豆腐块）
    ensure_cjk_fonts()

    window = QWidget()
    window.setObjectName("cardHost")
    window.setStyleSheet(render_qss(ns))

    family = resolve_font_family(ns["font"]["family"]["sans"])
    mono = resolve_font_family(ns["font"]["family"]["mono"])
    app.setFont(QFont(family, 13))

    root = QVBoxLayout(window)
    root.setContentsMargins(24, 20, 24, 20)
    root.setSpacing(12)

    title = QLabel("接口故障处置系统 · 令牌层样张")
    title.setObjectName("pageTitle")
    root.addWidget(title)

    caption = QLabel(
        f"配色模式 {mode} · 字体 {family} / 等宽 {mono} · "
        "这张图是真实运行渲染，用来核对令牌是否真的生效"
    )
    caption.setProperty("variant", "caption")
    caption.style().unpolish(caption)
    caption.style().polish(caption)
    root.addWidget(caption)

    grid = QGridLayout()
    grid.setSpacing(12)

    search = QLineEdit("连接超时")
    search.setPlaceholderText("接口码 / 归一错误码 / 关键词")
    grid.addWidget(QLabel("检索条"), 0, 0)
    grid.addWidget(search, 0, 1)

    scope = QComboBox()
    scope.addItems(["全部批次", "今日批次", "历史冷启动"])
    grid.addWidget(QLabel("批次范围"), 1, 0)
    grid.addWidget(scope, 1, 1)

    confirm = QCheckBox("含仅内部可见的处置结论")
    grid.addWidget(confirm, 2, 1)

    root.addLayout(grid)
    root.addWidget(_buttons())
    root.addWidget(_table())
    root.addWidget(_state_panels())

    window.resize(960, 620)
    return window


def render(mode: str, out_dir: Path) -> Path:
    window = build_window(mode)
    window.show()
    app = QApplication.instance()
    assert app is not None
    app.processEvents()
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"theme-gallery-{mode}.png"
    ok = window.grab().save(str(target))
    if not ok:
        raise RuntimeError(f"渲染失败：{target}")
    window.close()
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="渲染令牌层样张（真实运行，非设计稿）")
    parser.add_argument("--out", default=str(PROJECT_ROOT / "docs" / "screenshots"))
    parser.add_argument("--modes", default="light,dark")
    args = parser.parse_args(argv)

    app = QApplication(sys.argv[:1])
    out_dir = Path(args.out)
    written = []
    for mode in [m.strip() for m in args.modes.split(",") if m.strip()]:
        written.append(render(mode, out_dir))
    for path in written:
        print(f"已渲染：{path}（{path.stat().st_size} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
