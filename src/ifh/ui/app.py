"""主窗口骨架：三栏布局 + 七态齐备（不接业务逻辑）。

**本任务只搭容器**：任务 3 的目的是让后面每个功能任务（任务 48 起）都有
容器可填，而不是最后才拼界面。因此这里的数据一律来自 `ifh.ui.demo_data`
的固定演示数据，不接真实采集与检索逻辑。

布局（`uis/UI_BASELINE.md` 第二条：一屏一个主角）：

    ┌── 顶栏：产品名 / 采集状态灯 / 立即采集 ─────────────────────┐
    │ 左栏 240px        │ 中栏（主角）           │ 右栏           │
    │ 采集批次 + 状态灯  │ 检索条 + 故障簇表格     │ 处置依据卡     │
    └──────────────────┴────────────────────────┴───────────────┘
                      状态栏：批次 / 条数 / 耗时

主角是**中栏故障簇列表**：左栏与右栏的视觉权重都低于它，每屏只有一个
primary 按钮（确认写回 ITSM），未勾选结论时该按钮禁用（任务 11 接线）。

七态（默认 / 悬停 / 按下 / 焦点可见 / 禁用 / 加载 / 空与错）由
`set_ui_state()` 单独触发，每一态都能单独截出来核对。
"""

from __future__ import annotations

import sys
from enum import Enum
from typing import List, Optional, Sequence

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, QSize, Qt
from PySide6.QtGui import QAction, QFont, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListView,
    QMainWindow,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTableView,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from ifh.ui import demo_data as demo
from ifh.ui.icons import icon
from ifh.ui.motion import animate_button_press, animate_panel, animate_view_switch
from ifh.ui.theme import load_tokens, motion_plan, render_qss, resolve_font_family, token_value

#: 故障簇表格列定义：列名 + 是否数值列（数值列右对齐 + 等宽数字）
CLUSTER_COLUMNS: Sequence[tuple] = (
    ("故障簇", False),
    ("接口码", False),
    ("归一错误码", False),
    ("复发", True),
    ("最近出现", False),
    ("状态", False),
)

#: 采集状态 → 徽标语义（颜色 + 文字双编码，不靠颜色单独承载含义）
COLLECT_STATE_VARIANT = {
    "已采到": "badgeSuccess",
    "采集中断": "badgeDanger",
    "尚未采集": "badgeInfo",
    "采集中": "badgeWarning",
}


class UiState(str, Enum):
    """骨架支持的界面状态（七态）。"""

    DEFAULT = "default"
    HOVER = "hover"
    PRESSED = "pressed"
    FOCUS = "focus"
    DISABLED = "disabled"
    LOADING = "loading"
    EMPTY = "empty"
    ERROR = "error"


def _label(text: str, variant: str = "", name: str = "") -> QLabel:
    label = QLabel(text)
    if name:
        label.setObjectName(name)
    if variant:
        label.setProperty("variant", variant)
        label.style().unpolish(label)
        label.style().polish(label)
    return label


def _mono_font() -> QFont:
    """数值列字体：等宽 + 逐字对齐（Qt 侧等价于 tabular-nums）。"""
    ns = load_tokens()
    family = resolve_font_family(token_value(ns, "font.family.mono") or ["monospace"])
    font = QFont(family)
    font.setStyleHint(QFont.Monospace)
    font.setFixedPitch(True)
    return font


class ClusterTableModel(QAbstractTableModel):
    """故障簇表格模型。

    用 `QAbstractTableModel` 而不是 `QTableWidget`（基线第八节第 3 条）：
    后续接真实检索结果时只需换数据源，视图与排序不用重写。
    """

    def __init__(self, rows: Optional[Sequence[demo.DemoCluster]] = None, parent=None) -> None:
        super().__init__(parent)
        self._rows: List[demo.DemoCluster] = list(rows or [])

    # -- 基本接口 ---------------------------------------------------------
    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(CLUSTER_COLUMNS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):
        if role != Qt.DisplayRole or orientation != Qt.Horizontal:
            return None
        return CLUSTER_COLUMNS[section][0]

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        column = index.column()

        if role == Qt.DisplayRole:
            values = (
                row.cluster_name,
                row.interface_code,
                row.normalized_error_code,
                str(row.recurrence_count),
                row.last_seen_at,
                row.state,
            )
            return values[column]
        if role == Qt.TextAlignmentRole:
            if CLUSTER_COLUMNS[column][1]:
                return int(Qt.AlignRight | Qt.AlignVCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.FontRole and CLUSTER_COLUMNS[column][1]:
            return _mono_font()
        if role == Qt.ForegroundRole and column == len(CLUSTER_COLUMNS) - 1:
            # 状态列用语义四色而非 emoji 作图标（颜色 + 文字双编码，不靠颜色单独承载含义）
            ns = load_tokens()
            token = {
                "待确认": "color.semantic.warning",
                "已登记(持回执号)": "color.semantic.success",
                "已闭环": "color.semantic.success",
                "被复用": "color.semantic.info",
                "采集": "color.text.secondary",
                "归簇": "color.text.secondary",
            }.get(row.state, "color.text.secondary")
            return token_value(ns, token)
        if role == Qt.ToolTipRole:
            return f"{row.cluster_name}\n接口码 {row.interface_code}\n置信度 {row.confidence:.2f}"
        return None

    # -- 数据替换 ---------------------------------------------------------
    def set_rows(self, rows: Sequence[demo.DemoCluster]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()


class BatchListModel(QAbstractTableModel):
    """左栏采集批次列表（一列，带状态徽标语义）。"""

    def __init__(self, rows: Optional[Sequence[demo.DemoBatch]] = None, parent=None) -> None:
        super().__init__(parent)
        self._rows: List[demo.DemoBatch] = list(rows or [])

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else 1

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):
        return None

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        batch = self._rows[index.row()]
        if role == Qt.DisplayRole:
            return f"{batch.batch_date}\n{batch.source} · {batch.collected} 条"
        if role == Qt.ToolTipRole:
            suffix = f"\n{batch.note}" if batch.note else ""
            return f"采集状态：{batch.collect_state} · 失败 {batch.failures} 行{suffix}"
        if role == Qt.ForegroundRole:
            ns = load_tokens()
            token = {
                "已采到": "color.semantic.success",
                "采集中断": "color.semantic.danger",
                "尚未采集": "color.text.muted",
            }.get(batch.collect_state, "color.text.secondary")
            return token_value(ns, token)
        return None

    def set_rows(self, rows: Sequence[demo.DemoBatch]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()


class MainWindow(QMainWindow):
    """接口故障处置系统 · 主窗口骨架。"""

    def __init__(self, mode: str = "light", state: UiState = UiState.DEFAULT, parent=None) -> None:
        super().__init__(parent)
        self.mode = mode
        self.state = UiState.DEFAULT
        self.setObjectName("mainWindow")
        self.setWindowTitle("接口故障处置系统")

        ns = load_tokens(mode)
        self.setStyleSheet(render_qss(ns))
        self._ns = ns

        # 动效计划（任务 52）：默认开启动效；「关闭动效」设置项驱动降级
        self.motion_reduced = False
        self.motion_plan = motion_plan(enabled=True)

        self._build_toolbar()
        self._build_body()
        self._build_status_bar()
        self.set_ui_state(state)
        # 初始焦点给主角（故障簇列表），别让工具栏里的次要动作抢走焦点环
        self.cluster_table.setFocus()
        # 三处动效接线（任务 52）：按钮按下 1px / 面板进出 240ms / 视图切换 320ms
        self.attach_motion(self.motion_plan)

    # ---------------------------------------------------------------- 顶栏
    def _build_toolbar(self) -> None:
        bar = QToolBar(self)
        bar.setObjectName("topBar")
        bar.setMovable(False)
        bar.setIconSize(QSize(16, 16))

        title = _label("接口故障处置系统", name="pageTitle")
        title.setContentsMargins(0, 0, 0, 0)
        bar.addWidget(title)

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        bar.addWidget(spacer)

        self.status_light = _label("已采到", "badgeSuccess", "statusLight")
        bar.addWidget(self.status_light)

        # 「关闭动效」设置项（任务 52）：reduced-motion 降级开关
        from PySide6.QtWidgets import QCheckBox as _QCheckBox

        self.motion_toggle = _QCheckBox("关闭动效")
        self.motion_toggle.setObjectName("motionToggle")
        self.motion_toggle.setToolTip(
            "关闭全部过渡动画（等价 Web 端 prefers-reduced-motion: reduce）；"
            "界面状态照常切换，只是不再有动效"
        )
        self.motion_toggle.toggled.connect(
            lambda checked: self.set_motion_reduced(checked)
        )
        bar.addWidget(self.motion_toggle)

        self.collect_button = QPushButton("  立即采集")
        self.collect_button.setObjectName("collectButton")
        self.collect_button.setIcon(icon("refresh-cw"))
        self.collect_button.setProperty("variant", "ghost")
        self.collect_button.setToolTip("从投递目录采集当日错误流水")
        bar.addWidget(self.collect_button)

        self.addToolBar(bar)
        self.toolbar = bar

    # ---------------------------------------------------------------- 主体
    def _build_body(self) -> None:
        central = QWidget()
        central.setObjectName("centralWidget")
        layout = QVBoxLayout(central)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(12)

        self.error_banner = self._build_banner("errorBanner", demo.ERROR_STATE_TEXT)
        self.degraded_banner = self._build_banner(
            "degradedBanner", "模型不可达，已降级为精确错误码匹配 · 写回已禁用"
        )
        layout.addWidget(self.degraded_banner)
        layout.addWidget(self.error_banner)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setObjectName("mainSplitter")
        splitter.setChildrenCollapsible(False)

        splitter.addWidget(self._build_sidebar())
        splitter.addWidget(self._build_center())
        splitter.addWidget(self._build_evidence())

        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 3)
        splitter.setStretchFactor(2, 2)
        sidebar = token_value(self._ns, "size.sidebar") or "240px"
        splitter.setSizes([240, 640, 420])

        layout.addWidget(splitter, 1)
        self.splitter = splitter
        self.setCentralWidget(central)

    def _build_banner(self, name: str, text: str) -> QFrame:
        frame = QFrame()
        frame.setObjectName(name)
        frame.setVisible(False)
        inner = QHBoxLayout(frame)
        inner.setContentsMargins(12, 8, 12, 8)
        inner.setSpacing(8)

        glyph = QLabel()
        glyph.setPixmap(
            icon("triangle-alert", size=16, color_token="color.semantic.danger")
            .pixmap(16, 16)
        )
        inner.addWidget(glyph)
        inner.addWidget(_label(text, "error" if name == "errorBanner" else "muted"), 1)

        retry = QPushButton("  重试")
        retry.setObjectName("retryButton")
        retry.setIcon(icon("refresh-cw"))
        retry.setProperty("variant", "ghost")
        inner.addWidget(retry)
        if name == "errorBanner":
            self.retry_button = retry
        return frame

    def _build_sidebar(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        card.setMinimumWidth(200)
        card.setMaximumWidth(320)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(6)
        glyph = QLabel()
        glyph.setPixmap(icon("inbox", size=16).pixmap(16, 16))
        head.addWidget(glyph)
        head.addWidget(_label("采集批次", name="sectionTitle"))
        head.addStretch(1)
        layout.addLayout(head)

        strip = QFrame()
        strip.setObjectName("statusStrip")
        strip_layout = QHBoxLayout(strip)
        strip_layout.setContentsMargins(8, 6, 8, 6)
        strip_layout.setSpacing(6)
        strip_layout.addWidget(_label("采集状态", "caption"))
        self.batch_state_badge = _label("已采到", "badgeSuccess")
        strip_layout.addWidget(self.batch_state_badge)
        strip_layout.addStretch(1)
        layout.addWidget(strip)

        self.batch_list = QListView()
        self.batch_list.setObjectName("batchList")
        self.batch_model = BatchListModel(demo.DEMO_BATCHES, self)
        self.batch_list.setModel(self.batch_model)
        self.batch_list.setWordWrap(True)
        layout.addWidget(self.batch_list, 1)

        self.batch_footer = _label("本轮 8 条 · 失败 0 行", "caption")
        layout.addWidget(self.batch_footer)

        return card

    def _build_center(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(6)
        glyph = QLabel()
        glyph.setPixmap(icon("layers", size=16).pixmap(16, 16))
        head.addWidget(glyph)
        head.addWidget(_label("故障簇", name="sectionTitle"))
        head.addStretch(1)
        self.cluster_count_label = _label("5 个故障簇", "caption")
        head.addWidget(self.cluster_count_label)
        layout.addLayout(head)

        # 检索条：四过滤面（任务 48 接线，本任务只摆容器）
        filters = QHBoxLayout()
        filters.setSpacing(8)
        self.filter_interface = QComboBox()
        self.filter_interface.setObjectName("filterInterface")
        self.filter_interface.addItems(["全部接口码", "HIS-ORDER-SUBMIT", "LIS-REPORT-PUSH"])
        self.filter_error_code = QComboBox()
        self.filter_error_code.setObjectName("filterErrorCode")
        self.filter_error_code.addItems(["全部错误码", "CONN_TIMEOUT", "FIELD_MISSING"])
        self.filter_keyword = QLineEdit()
        self.filter_keyword.setObjectName("filterKeyword")
        self.filter_keyword.setPlaceholderText("关键词：连接超时 / 补字典字段")
        self.filter_batch = QComboBox()
        self.filter_batch.setObjectName("filterBatch")
        self.filter_batch.addItems(["全部批次", "本轮批次", "历史冷启动"])
        for widget in (self.filter_interface, self.filter_error_code, self.filter_keyword, self.filter_batch):
            filters.addWidget(widget)
        filters.addStretch(1)
        layout.addLayout(filters)

        self.cluster_table = QTableView()
        self.cluster_table.setObjectName("clusterTable")
        self.cluster_model = ClusterTableModel(demo.DEMO_CLUSTERS, self)
        self.cluster_table.setModel(self.cluster_model)
        self.cluster_table.setAlternatingRowColors(True)
        self.cluster_table.setShowGrid(False)
        self.cluster_table.setSelectionBehavior(QTableView.SelectRows)
        self.cluster_table.setSelectionMode(QTableView.SingleSelection)
        self.cluster_table.verticalHeader().setVisible(False)
        self.cluster_table.verticalHeader().setDefaultSectionSize(32)
        header = self.cluster_table.horizontalHeader()
        header.setHighlightSections(False)
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setSectionResizeMode(len(CLUSTER_COLUMNS) - 1, QHeaderView.Stretch)
        self.cluster_table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self.cluster_summary = _label("已选 0 条 · 共 5 个故障簇", "caption")

        # 空态 / 加载态覆盖页：与表格同位切换（stacked widget），不叠两层
        self.cluster_stack = QStackedWidget()
        self.cluster_stack.setObjectName("clusterStack")

        self.cluster_table_page = QWidget()
        table_page_layout = QVBoxLayout(self.cluster_table_page)
        table_page_layout.setContentsMargins(0, 0, 0, 0)
        table_page_layout.addWidget(self.cluster_table)
        self.cluster_stack.addWidget(self.cluster_table_page)

        self.state_overlay = QWidget()
        self.state_overlay.setObjectName("stateOverlay")
        overlay_layout = QVBoxLayout(self.state_overlay)
        overlay_layout.setContentsMargins(24, 24, 24, 24)
        overlay_layout.setSpacing(8)
        overlay_layout.setAlignment(Qt.AlignCenter)
        self.overlay_icon = QLabel()
        self.overlay_icon.setAlignment(Qt.AlignCenter)
        self.overlay_title = _label("", "empty")
        self.overlay_title.setAlignment(Qt.AlignCenter)
        self.overlay_action = QPushButton("  去投递目录放当日流水")
        self.overlay_action.setObjectName("overlayAction")
        self.overlay_action.setIcon(icon("inbox"))
        self.overlay_action.setProperty("variant", "ghost")
        overlay_layout.addWidget(self.overlay_icon)
        overlay_layout.addWidget(self.overlay_title)
        overlay_layout.addWidget(self.overlay_action)

        self.loading_bar = QProgressBar()
        self.loading_bar.setObjectName("loadingBar")
        self.loading_bar.setRange(0, 0)  # 不确定进度
        self.loading_bar.setTextVisible(False)
        self.loading_bar.setVisible(False)
        overlay_layout.addWidget(self.loading_bar)

        # 骨架屏（任务 52）：加载态用占位块而非转圈 spinner
        self.skeleton = self._build_skeleton()
        overlay_layout.addWidget(self.skeleton)

        self.cluster_stack.addWidget(self.state_overlay)
        layout.addWidget(self.cluster_stack, 1)
        layout.addWidget(self.cluster_summary)

        return card

    def _build_skeleton(self) -> QWidget:
        """骨架屏：三行占位块（令牌灰，宽度递减），加载态替代真实内容。

        颜色走 theme.qss 的 ``#skeletonBlock`` 规则（令牌取色），代码零裸色值。
        """
        frame = QWidget()
        frame.setObjectName("skeleton")
        vlayout = QVBoxLayout(frame)
        vlayout.setContentsMargins(0, 8, 0, 8)
        vlayout.setSpacing(10)
        # 三行不等宽占位（stretch 比例模拟 70% / 90% / 55%）
        for left_stretch, right_stretch in ((3, 1), (1, 0), (9, 4)):
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(0)
            block = QFrame()
            block.setObjectName("skeletonBlock")
            block.setFixedHeight(18)
            row.addWidget(block, left_stretch)
            if right_stretch:
                row.addSpacing(8)
                row.addStretch(right_stretch)
            vlayout.addLayout(row)
        vlayout.addStretch(1)
        frame.setVisible(False)
        return frame

    def _build_evidence(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        card.setMinimumWidth(280)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(6)
        glyph = QLabel()
        glyph.setPixmap(icon("file-text", size=16).pixmap(16, 16))
        head.addWidget(glyph)
        head.addWidget(_label("处置依据卡", name="sectionTitle"))
        head.addStretch(1)
        self.evidence_header = _label("待确认 1 条", "caption")
        head.addWidget(self.evidence_header)
        layout.addLayout(head)

        self.evidence_scroll = QScrollArea()
        self.evidence_scroll.setObjectName("evidenceScroll")
        self.evidence_scroll.setWidgetResizable(True)
        self.evidence_scroll.setFrameShape(QFrame.NoFrame)
        self.evidence_container = QWidget()
        self.evidence_container.setObjectName("evidenceContainer")
        self.evidence_layout = QVBoxLayout(self.evidence_container)
        self.evidence_layout.setContentsMargins(0, 0, 0, 0)
        self.evidence_layout.setSpacing(8)
        self.evidence_layout.addStretch(1)
        self.evidence_scroll.setWidget(self.evidence_container)
        layout.addWidget(self.evidence_scroll, 1)

        self.writeback_button = QPushButton("  确认写回 ITSM")
        self.writeback_button.setObjectName("writebackButton")
        self.writeback_button.setIcon(icon("send", color_token="color.primary.on"))
        self.writeback_button.setProperty("variant", "primary")
        self.writeback_button.setEnabled(False)
        self.writeback_button.setToolTip("逐条勾选结论后才能写回")
        layout.addWidget(self.writeback_button)

        return card

    def _build_status_bar(self) -> None:
        status = self.statusBar()
        status.setObjectName("statusStrip")
        self.status_message = _label("批次 某日 08:12 · 故障事实 8 条 · 耗时 0.04s", "caption")
        status.addWidget(self.status_message)

    # ------------------------------------------------------------ 依据卡
    def _render_evidence(
        self,
        conclusions: Sequence[demo.DemoConclusion],
        empty_text: str = "",
    ) -> None:
        # 出处预览标签（任务 50）先摘出来保活：清屏会 deleteLater 布局里的 widget
        preview = getattr(self, "source_preview_label", None)
        if preview is not None:
            preview.setParent(None)
        while self.evidence_layout.count():
            item = self.evidence_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.evidence_layout.addStretch(1)

        if not conclusions and empty_text:
            placeholder = _label(empty_text, "empty")
            placeholder.setObjectName("evidenceEmpty")
            placeholder.setWordWrap(True)
            self.evidence_layout.insertWidget(self.evidence_layout.count() - 1, placeholder)

        for conclusion in conclusions:
            self.evidence_layout.insertWidget(self.evidence_layout.count() - 1, self._evidence_card(conclusion))

        if preview is not None:
            self.evidence_layout.addWidget(preview)

    def _evidence_card(self, conclusion: demo.DemoConclusion) -> QWidget:
        frame = QFrame()
        frame.setObjectName("panel")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        text = QLabel(conclusion.conclusion)
        text.setWordWrap(True)
        text.setObjectName("conclusionText")
        layout.addWidget(text)

        layout.addWidget(self._meta_row("clock", f"{conclusion.occurred_at} · {conclusion.handled_by}"))
        layout.addWidget(
            self._meta_row(
                "external-link",
                f"出处 {conclusion.source_ref} · 第 {conclusion.source_line} 行",
            )
        )
        layout.addWidget(
            self._meta_row(
                "receipt",
                f"{conclusion.receipt_id or '无回执号（历史工单导入）'} · "
                f"置信度 {conclusion.confidence:.2f} · 复发 {conclusion.recurrence_count} 次",
            )
        )

        action = QPushButton("  点回原始记录")
        action.setObjectName("openSourceButton")
        action.setIcon(icon("external-link"))
        action.setProperty("variant", "ghost")
        action.setToolTip(f"打开 {conclusion.source_ref} 并定位到第 {conclusion.source_line} 行")
        layout.addWidget(action)
        return frame

    def _meta_row(self, icon_name: str, text: str) -> QWidget:
        row = QWidget()
        row.setObjectName("metaRow")
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(6)
        glyph = QLabel()
        glyph.setPixmap(icon(icon_name, size=14).pixmap(14, 14))
        row_layout.addWidget(glyph)
        row_layout.addWidget(_label(text, "caption"), 1)
        return row

    # -------------------------------------------------------------- 状态
    def set_ui_state(self, state: UiState | str) -> None:
        """切到某个界面状态（七态每一态都能单独触发）。

        悬停 / 按下两态在离屏渲染里无法合成指针事件，因此用动态属性复刻
        同样的视觉处理（见 theme.qss 的「交互态镜像」段）；真实控件的
        `:hover` / `:pressed` 规则同时存在，正常运行时以真实指针状态为准。
        """
        state = UiState(state) if not isinstance(state, UiState) else state
        self.state = state

        self.error_banner.setVisible(state is UiState.ERROR)
        self.degraded_banner.setVisible(False)

        self.loading_bar.setVisible(state is UiState.LOADING)
        # 骨架屏（任务 52）：加载态用占位块替代真实内容
        self.skeleton.setVisible(state is UiState.LOADING)
        self.state_overlay.setVisible(state in {UiState.EMPTY, UiState.LOADING})
        # 空 / 错 / 加载走覆盖页，其余走表格页
        target_index = 1 if state in {UiState.EMPTY, UiState.LOADING, UiState.ERROR} else 0
        # 视图切换走 320ms 动效（reduced-motion 时归 0 直接切换）
        attach_motion = getattr(self, "_animate_view_switch", None)
        if attach_motion is not None and self.cluster_stack.currentIndex() != target_index:
            attach_motion(self.cluster_stack.currentIndex(), target_index)
        else:
            self.cluster_stack.setCurrentIndex(target_index)

        self.writeback_button.setEnabled(False)
        self.writeback_button.setProperty("state", "")
        self.collect_button.setProperty("state", "")
        self.overlay_action.setProperty("state", "")

        if state is UiState.LOADING:
            self.cluster_model.set_rows([])
            self._render_evidence([], "采集中，还没有生成依据卡。")
            self.overlay_icon.setPixmap(icon("loader-circle", size=20).pixmap(20, 20))
            self.overlay_title.setText(demo.LOADING_STATE_TEXT)
            self.overlay_action.setText("  " + demo.LOADING_STATE_DETAIL)
            self.overlay_action.setEnabled(False)
            self.status_light.setText("采集中")
            self.status_light.setProperty("variant", "badgeWarning")
            self.batch_state_badge.setText("采集中")
            self.batch_state_badge.setProperty("variant", "badgeWarning")
            self.cluster_count_label.setText("采集中…")
            self.cluster_summary.setText(demo.LOADING_STATE_DETAIL)
            self.evidence_header.setText("暂无结论")
        elif state is UiState.EMPTY:
            self.cluster_model.set_rows([])
            self._render_evidence([], "今天还没有错误流水，检索不到历史先例。")
            self.overlay_icon.setPixmap(icon("inbox", size=20).pixmap(20, 20))
            self.overlay_title.setText(demo.EMPTY_STATE_TEXT)
            self.overlay_action.setText("  " + demo.EMPTY_STATE_ACTION)
            self.overlay_action.setEnabled(True)
            self.status_light.setText("尚未采集")
            self.status_light.setProperty("variant", "badgeInfo")
            self.batch_state_badge.setText("尚未采集")
            self.batch_state_badge.setProperty("variant", "badgeInfo")
            self.cluster_count_label.setText("0 个故障簇")
            self.cluster_summary.setText("本轮没有采集到故障事实")
            self.evidence_header.setText("暂无结论")
        elif state is UiState.ERROR:
            self.cluster_model.set_rows([])
            # 采集中断时禁止说「首次出现 · 无先例」：没采全不等于没发生过（R8）
            self._render_evidence([], "本次未采全，无法判断是不是首次出现。")
            self.overlay_icon.setPixmap(icon("circle-x", size=20).pixmap(20, 20))
            self.overlay_title.setText(demo.ERROR_STATE_TEXT)
            self.overlay_action.setText("  " + demo.ERROR_STATE_ACTION)
            self.overlay_action.setEnabled(True)
            self.status_light.setText("采集中断")
            self.status_light.setProperty("variant", "badgeDanger")
            self.batch_state_badge.setText("采集中断")
            self.batch_state_badge.setProperty("variant", "badgeDanger")
            self.cluster_count_label.setText("采集中断")
            self.cluster_summary.setText(f"错误码 {demo.ERROR_STATE_CODE} · 未采到不等于没有故障")
            self.evidence_header.setText("暂无结论")
        else:
            self.cluster_model.set_rows(demo.clusters_for_state(state.value))
            self._render_evidence(demo.DEMO_CONCLUSIONS)
            self.overlay_icon.setPixmap(icon("layers", size=20).pixmap(20, 20))
            self.overlay_title.setText("")
            self.overlay_action.setText("  去投递目录放当日流水")
            self.overlay_action.setEnabled(True)
            self.status_light.setText("已采到")
            self.status_light.setProperty("variant", "badgeSuccess")
            self.batch_state_badge.setText("已采到")
            self.batch_state_badge.setProperty("variant", "badgeSuccess")
            self.cluster_count_label.setText(f"{len(demo.DEMO_CLUSTERS)} 个故障簇")
            self.cluster_summary.setText("已选 0 条 · 共 5 个故障簇")
            self.evidence_header.setText("待确认 3 条")

        if state is UiState.DISABLED:
            self.writeback_button.setEnabled(False)
            self.writeback_button.setToolTip("写回已禁用：未勾选任何结论")
        elif state is UiState.HOVER:
            self.writeback_button.setProperty("state", "hover")
        elif state is UiState.PRESSED:
            self.writeback_button.setProperty("state", "pressed")
        elif state is UiState.FOCUS:
            self.filter_keyword.setFocus()

        for widget in (self.status_light, self.batch_state_badge, self.writeback_button,
                       self.collect_button, self.overlay_action):
            widget.style().unpolish(widget)
            widget.style().polish(widget)

    # -------------------------------------------------------------- 便捷
    def status_text(self) -> str:
        return self.status_message.text()

    # -------------------------------------------------- 真实数据接线（任务 48 起）
    def attach_controller(self, controller) -> None:
        """把工作台控制器接进骨架容器：四过滤面 / 表格选中 / 写回闸门 / 分页 / 导出 / 快捷键。

        接线后中栏数据来自 ``search_fused`` 真实检索结果，右栏依据卡每条带出处
        行号；演示数据路径（``set_ui_state``）不受影响，骨架测试照常。
        """
        self.controller = controller

        # 四过滤面：任一变化即重新检索（组合生效）
        self.filter_interface.currentTextChanged.connect(lambda _t: controller.apply_filters())
        self.filter_error_code.currentTextChanged.connect(lambda _t: controller.apply_filters())
        self.filter_batch.currentTextChanged.connect(lambda _t: controller.apply_filters())
        self.filter_keyword.textChanged.connect(lambda _t: controller.apply_filters())

        # 表格选中 → 右栏依据卡
        self.cluster_table.selectionModel().selectionChanged.connect(self._on_cluster_selection)

        # 写回按钮 → 控制器闸门（未勾选/降级禁用；点击走 writeback_handler）
        self.writeback_button.clicked.connect(lambda: controller.request_writeback())

        # 出处预览标签（右栏底部）：点回原始记录的脱敏预览落点
        self.source_preview_label = _label("", "caption")
        self.source_preview_label.setObjectName("sourcePreview")
        self.source_preview_label.setWordWrap(True)
        self.source_preview_label.setVisible(False)
        self.evidence_layout.addWidget(self.source_preview_label)

        # 分页控件 + 导出按钮（任务 49；ghost 变体——全窗口 primary 仍只有写回一个）
        page_row = QHBoxLayout()
        page_row.setSpacing(6)
        self.page_prev = QPushButton("  上一页")
        self.page_prev.setObjectName("pagePrev")
        self.page_prev.setProperty("variant", "ghost")
        self.page_prev.setIcon(icon("chevron-right"))
        self.page_prev.clicked.connect(lambda: (controller.prev_page(), self.cluster_table.scrollToTop()))
        self.page_next = QPushButton("  下一页")
        self.page_next.setObjectName("pageNext")
        self.page_next.setProperty("variant", "ghost")
        self.page_next.setIcon(icon("chevron-right"))
        self.page_next.clicked.connect(lambda: (controller.next_page(), self.cluster_table.scrollToTop()))
        self.page_label = _label("第 1/1 页", "caption")
        self.page_label.setObjectName("pageLabel")
        # 页大小可调（任务 49：超过 200 行分页，页大小可配）
        self.page_size_combo = QComboBox()
        self.page_size_combo.setObjectName("pageSizeCombo")
        self.page_size_combo.addItems(["50 条/页", "100 条/页", "200 条/页", "500 条/页"])
        self.page_size_combo.setCurrentIndex(2)  # 默认 200
        self.page_size_combo.currentIndexChanged.connect(
            lambda _i: (controller.set_page_size(self._page_size_value()),
                        controller._set_table_rows(controller.page_clusters))
        )
        self.export_button = QPushButton("  导出本页 CSV")
        self.export_button.setObjectName("exportButton")
        self.export_button.setProperty("variant", "ghost")
        self.export_button.setIcon(icon("file-text"))
        self.export_button.setToolTip("导出当前页故障簇（与台账导出共用同一 CSV 写入器）")
        #: 导出动作注入点（测试/运行层赋 callable；缺省点击无副作用）。
        self.export_action = None
        self.export_button.clicked.connect(self._on_export_clicked)
        page_row.addWidget(self.page_prev)
        page_row.addWidget(self.page_next)
        page_row.addWidget(self.page_label)
        page_row.addWidget(self.page_size_combo)
        page_row.addStretch(1)
        page_row.addWidget(self.export_button)
        # 插到 cluster_summary 之前
        self._center_layout_insert(page_row)

        # 键盘可达（任务 12）：Ctrl+K 聚焦检索 / Ctrl+Enter 写回 / Esc 收起依据卡
        from PySide6.QtGui import QKeySequence, QShortcut

        QShortcut(QKeySequence("Ctrl+K"), self, activated=lambda: self.filter_keyword.setFocus())
        QShortcut(QKeySequence("Ctrl+Enter"), self, activated=self._on_writeback_shortcut)
        QShortcut(QKeySequence("Escape"), self, activated=self._collapse_evidence)

        # 依据卡键盘导航（任务 50）：Up/Down 切换结论、Esc 收起面板
        self.evidence_scroll.setFocusPolicy(Qt.StrongFocus)
        self._evidence_key_filter = _EvidenceKeyFilter(controller, self)
        self.evidence_scroll.viewport().installEventFilter(self._evidence_key_filter)
        self.evidence_scroll.installEventFilter(self._evidence_key_filter)

        # Enter 展开依据卡（任务 12 键盘可达）：表格上按 Enter → 焦点进依据卡面板
        self._table_enter_filter = _TableEnterFilter(self)
        self.cluster_table.installEventFilter(self._table_enter_filter)

        # 导出缺省动作：当前页故障簇 → out/cluster_export.csv（测试/运行层可覆盖）
        def _default_export() -> None:
            from pathlib import Path

            out_path = Path("out") / "cluster_export.csv"
            controller.export_current_page(out_path)
            controller.set_status(
                f"已导出当前页 {len(controller.page_clusters)} 簇 → {out_path}",
            )

        self.export_action = _default_export

        controller.refresh_filter_options()
        controller.refresh_batches()
        controller.apply_filters()

    def _center_layout_insert(self, row_layout) -> None:
        """把分页/导出行插进中栏卡片布局（cluster_summary 之前）。"""
        card = self.cluster_stack.parentWidget()
        layout = card.layout() if card is not None else None
        if layout is None:
            return
        # cluster_summary 是中栏布局最后一个 widget：找到它的位置插入
        index = layout.indexOf(self.cluster_summary)
        if index >= 0:
            layout.insertLayout(index, row_layout)
        else:
            layout.addLayout(row_layout)

    def _on_cluster_selection(self, selected, deselected) -> None:
        """表格选中行 → 控制器渲染该簇的依据卡（Enter/方向键/鼠标同一路径）。"""
        controller = getattr(self, "controller", None)
        if controller is None:
            return
        indexes = selected.indexes()
        if not indexes:
            return
        row = indexes[0].row()
        cluster = controller.page_clusters[row] if row < len(controller.page_clusters) else None
        if cluster is not None:
            controller.select_cluster(cluster.cluster_id)

    def _on_export_clicked(self) -> None:
        if self.export_action is not None:
            self.export_action()

    def _page_size_value(self) -> int:
        """页大小下拉 → 整数（「200 条/页」→ 200）。"""
        text = self.page_size_combo.currentText()
        digits = "".join(ch for ch in text if ch.isdigit())
        return int(digits) if digits else 200

    # -------------------------------------------------- 动效接线（任务 52）
    def attach_motion(self, plan: dict) -> None:
        """把动效计划接到三处动效：按钮按下 1px / 面板进出 240ms / 视图切换 320ms。

        幂等：重复调用会重挂（motion.py 内部先断旧连接）。plan 时长为 0 时
        （reduced-motion）各 animate_* 立即落终态，不创建动画对象。
        """
        self.motion_plan = plan
        # 处 1：按钮按下 1px 偏移（主操作 + 采集/重试等可点按钮）
        for button in (self.writeback_button, self.collect_button):
            animate_button_press(button, plan)
        # 处 2/3 由调用方触发：依据卡面板进出走 animate_panel，
        # 视图切换走 _animate_view_switch（set_ui_state / apply_filters 已接）。

    def _animate_view_switch(self, from_index: int, to_index: int) -> None:
        """中栏视图切换（表格 ↔ 空/错/加载覆盖页）走 320ms 动效。"""
        animate_view_switch(self.cluster_stack, from_index, to_index, self.motion_plan)

    def animate_evidence_panel(self, show: bool) -> None:
        """依据卡面板进出走 240ms 动效（reduced-motion 时直接显隐）。"""
        animate_panel(self.evidence_scroll, show, self.motion_plan)

    def set_motion_reduced(self, reduced: bool, *, store=None) -> None:
        """「关闭动效」设置项：切计划 + 持久化到 settings 表（有 store 时）。"""
        self.motion_reduced = reduced
        self.attach_motion(motion_plan(enabled=not reduced))
        if store is not None:
            store.set_setting(
                "motion_reduced", "1" if reduced else "0",
                note="关闭动效：全部过渡时长归 0（等价 prefers-reduced-motion）",
            )
        if hasattr(self, "motion_toggle"):
            self.motion_toggle.blockSignals(True)
            self.motion_toggle.setChecked(reduced)
            self.motion_toggle.blockSignals(False)

    def _on_writeback_shortcut(self) -> None:
        if self.writeback_button.isEnabled():
            self.writeback_button.click()

    def _collapse_evidence(self) -> None:
        """Esc 收起依据卡面板：清空选中与勾选，回到「选一条看依据」提示。"""
        controller = getattr(self, "controller", None)
        preview = getattr(self, "source_preview_label", None)
        if preview is not None:
            preview.setVisible(False)
        if controller is None:
            return
        controller.clear_conclusion_selection()
        controller.selected_cluster_id = ""
        controller.checked_conclusions = []
        controller._render_evidence_empty("在左侧故障簇里选一条，查看它的处置依据卡。")
        controller._update_writeback_gate()

    def _make_source_button(self, conclusion) -> QPushButton:
        """依据卡上的「点回原始记录」按钮（任务 50）：脱敏预览落右栏底部。"""
        controller = getattr(self, "controller", None)
        button = QPushButton("  点回原始记录")
        button.setObjectName("openSourceButton")
        button.setIcon(icon("external-link"))
        button.setProperty("variant", "ghost")
        button.setToolTip(f"打开 {conclusion.source_ref} 并定位到第 {conclusion.source_line} 行")

        def _open() -> None:
            if controller is not None:
                controller.show_source_preview(conclusion)

        button.clicked.connect(_open)
        return button


class _EvidenceKeyFilter(QObject):
    """依据卡区域的键盘事件过滤器：Up/Down 切换结论，Esc 收起面板。"""

    def __init__(self, controller, window) -> None:
        super().__init__()
        self.controller = controller
        self.window = window

    def eventFilter(self, watched, event):  # noqa: N802
        from PySide6.QtCore import QEvent

        if event.type() == QEvent.KeyPress:
            key = event.key()
            if key in (Qt.Key_Up, Qt.Key_Down):
                self.controller.move_conclusion_selection(
                    -1 if key == Qt.Key_Up else 1,
                )
                return True
            if key == Qt.Key_Escape:
                self.window._collapse_evidence()
                return True
        return super().eventFilter(watched, event)


class _TableEnterFilter(QObject):
    """故障簇表格键盘事件过滤器：Enter 展开依据卡（焦点进右栏面板）。"""

    def __init__(self, window) -> None:
        super().__init__()
        self.window = window

    def eventFilter(self, watched, event):  # noqa: N802
        from PySide6.QtCore import QEvent

        if event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.window.evidence_scroll.setFocus()
            return True
        return super().eventFilter(watched, event)


def build_main_window(
    mode: str = "light",
    state: UiState = UiState.DEFAULT,
) -> MainWindow:
    """造一个主窗口骨架（渲染脚本与测试都用这个入口）。"""
    return MainWindow(mode=mode, state=state)


def run(mode: str = "light") -> int:
    """真跑一次主窗口（桌面常驻小工具的入口，后续任务接托盘与 worker）。"""
    from ifh.ui.fonts import ensure_cjk_fonts

    app = QApplication.instance() or QApplication(sys.argv[:1])
    ensure_cjk_fonts()  # 注册系统 CJK 字体（真实桌面 Qt 本就有，重复注册无害；离屏兜底）
    ns = load_tokens(mode)
    app.setFont(QFont(resolve_font_family(token_value(ns, "font.family.sans") or ["sans-serif"]), 13))
    window = build_main_window(mode)
    window.resize(1440, 900)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(run())
