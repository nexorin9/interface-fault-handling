"""工作台控制器（任务 48 起）：把真实检索层接进主窗口容器，不用假数据。

职责（对齐 task.json id 48–51）：

- **左栏**接采集批次列表与状态灯位：批次来自证据库 ``fault_batches``（无库时
  从业余事实派生），状态灯三态（已采到/采集中断/尚未采集）+ 凭据失效报
  「凭据无效」而非「无历史」（R8）；
- **中栏**接故障簇表格：数据来自 ``search_fused`` 融合检索结果（四过滤面：
  接口码/标准化错误码/关键词/批次，可组合），不是演示假数据；
- **右栏**接依据卡：展示检索命中的结论，每条带出处行号（R1 点回原始记录）；
- **写回闸门**：逐条勾选结论后才启用「确认写回 ITSM」（任务 11 主路径接线）；
  模型不可达时降级黄条 + 写回禁用（任务 51）。

控制器只操作窗口控件与引擎函数，不拥有 QApplication——离屏测试可直跑。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

from ifh.engine.evidence import (
    build_evidence_cards,
    lookup_source_line,
    no_precedent_note,
)
from ifh.engine.retrieve import search_fused, index_by_group, group_key
from ifh.models import CollectState, EvidenceCard, FaultFact
from ifh.storage.store import EvidenceStore
from ifh.ui.demo_data import DemoBatch, DemoCluster


@dataclass
class FilterState:
    """检索条四过滤面的当前取值（「全部…」= None）。"""

    interface_code: Optional[str] = None
    normalized_error_code: Optional[str] = None
    keyword: Optional[str] = None
    batch_date: Optional[str] = None

    def as_query(self) -> Dict[str, Any]:
        return {
            "interface_code": self.interface_code,
            "normalized_error_code": self.normalized_error_code,
            "keyword": self.keyword,
            "batch_date": self.batch_date,
        }


class WorkbenchController:
    """主窗口 ↔ 真实检索层的接线控制器。"""

    #: 故障簇表格一次展示的簇数上限（超过走分页，任务 49）。
    PAGE_SIZE_DEFAULT = 200

    def __init__(
        self,
        window: Any,
        *,
        facts: Optional[Sequence[FaultFact]] = None,
        store: Optional[EvidenceStore] = None,
        semantic_scorer: Any = None,
    ) -> None:
        self.window = window
        self._facts: List[FaultFact] = list(facts or [])
        self.store = store
        self.semantic_scorer = semantic_scorer
        self.filters = FilterState()
        self.selected_cluster_id: str = ""
        self.checked_conclusions: List[str] = []
        self.degraded = False
        self.degraded_reason = ""
        # 任务 49：分页状态
        self.page_size = self.PAGE_SIZE_DEFAULT
        self.current_page = 0
        self.all_visible_clusters: List[DemoCluster] = []
        # 出处文件候选目录（投递目录/样例目录；run() 与测试注入）
        self.source_search_dirs: List[Any] = []
        # 写回处理器：窗口「确认写回 ITSM」点击后由 app 层注入（主路径协调器）
        self.writeback_handler: Optional[Any] = None

    # ---------------------------------------------------------------- 数据源

    @property
    def facts(self) -> List[FaultFact]:
        return list(self._facts)

    def set_facts(self, facts: Sequence[FaultFact]) -> None:
        self._facts = list(facts)
        self.refresh_filter_options()
        self.apply_filters()

    def all_clusters(self) -> List[DemoCluster]:
        """从事实库按归簇辅助键聚出故障簇（检索层的展示口径）。"""
        grouped = index_by_group(self._facts)
        clusters: List[DemoCluster] = []
        for key, members in grouped.items():
            interface, code = key.split("|", 1)
            last_seen = max((m.event_time for m in members), default="")
            recurrence = len(members)
            states = {m.state for m in members}
            state = "待确认" if "待确认" in states else (sorted(states)[0] if states else "采集")
            clusters.append(DemoCluster(
                cluster_id=f"cluster-{interface}-{code}",
                cluster_name=f"{interface} {code}".strip(),
                interface_code=interface,
                normalized_error_code=code,
                recurrence_count=recurrence,
                last_seen_at=last_seen,
                state=state,
                confidence=min(1.0, 0.5 + 0.1 * recurrence),
            ))
        clusters.sort(key=lambda c: (-c.recurrence_count, c.last_seen_at, c.cluster_id))
        return clusters

    # ---------------------------------------------------------------- 过滤面

    def refresh_filter_options(self) -> None:
        """四过滤面下拉选项来自真实事实（接口码/错误码/批次），保留「全部」项。"""
        interfaces = sorted({f.interface_code for f in self._facts if f.interface_code})
        codes = sorted({f.normalized_error_code for f in self._facts if f.normalized_error_code})
        batches = sorted({f.batch_date for f in self._facts if f.batch_date})

        self._fill_combo(self.window.filter_interface, "全部接口码", interfaces)
        self._fill_combo(self.window.filter_error_code, "全部错误码", codes)
        self._fill_combo(self.window.filter_batch, "全部批次", batches)

    @staticmethod
    def _fill_combo(combo: Any, all_label: str, values: Sequence[str]) -> None:
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(all_label)
        for value in values:
            combo.addItem(value)
        combo.setCurrentIndex(0)
        combo.blockSignals(False)

    def read_filters(self) -> FilterState:
        """从控件读当前四过滤面取值（「全部…」→ None）。"""
        def _value(combo: Any, all_label: str) -> Optional[str]:
            text = combo.currentText()
            return None if text == all_label else text

        keyword = self.window.filter_keyword.text().strip()
        return FilterState(
            interface_code=_value(self.window.filter_interface, "全部接口码"),
            normalized_error_code=_value(self.window.filter_error_code, "全部错误码"),
            keyword=keyword or None,
            batch_date=_value(self.window.filter_batch, "全部批次"),
        )

    def apply_filters(self) -> List[DemoCluster]:
        """四过滤面组合检索 → 中栏故障簇表格（真实检索结果，不是假数据）。

        阈值口径：任一过滤面生效时按融合检索阈值淘汰低相关候选（先卡阈值）；
        四过滤面全空时展示全量簇（threshold=0，没有检索条件就没有「不相关」）。
        """
        self.filters = self.read_filters()
        query = self.filters.as_query()
        any_filter = any(query.values())
        hits = search_fused(
            self._facts,
            interface_code=query["interface_code"],
            normalized_error_code=query["normalized_error_code"],
            keyword=query["keyword"],
            batch_date=query["batch_date"],
            top_k=0,  # 取全量再聚簇展示
            threshold=0.3 if any_filter else 0.0,
            semantic_scorer=self.semantic_scorer,
        )
        hit_facts = {hit.fact.fact_id: hit for hit in hits}
        # 过滤面生效：只展示命中的簇（无命中 = 空态，给下一步动作）
        matched_keys = {group_key(hit.fact) for hit in hits}
        clusters = [c for c in self.all_clusters()
                    if f"{c.interface_code}|{c.normalized_error_code}" in matched_keys]
        # 有命中时按命中分数排序（融合分高的簇在前）
        if hits:
            best_score: Dict[str, float] = {}
            for hit in hits:
                key = group_key(hit.fact)
                best_score[key] = max(best_score.get(key, 0.0), hit.score)
            clusters.sort(key=lambda c: -best_score.get(f"{c.interface_code}|{c.normalized_error_code}", 0.0))

        self.all_visible_clusters = clusters
        self.current_page = 0
        self._set_table_rows(self.page_clusters)
        self.window.cluster_count_label.setText(f"{len(clusters)} 个故障簇")
        self.window.cluster_summary.setText(
            f"已选 {len(self.checked_conclusions)} 条 · 共 {len(clusters)} 个故障簇"
        )
        if not clusters:
            self._switch_view(1)
            self._render_no_match()
            # 空态给下一步动作（不是一句「暂无数据」）：放流水 / 先跑一次采集
            self.window.overlay_title.setText("今天还没有可检索的故障簇")
            self.window.overlay_action.setText("  去投递目录放当日流水")
            self.window.overlay_action.setEnabled(True)
        else:
            self._switch_view(0)
            if self.selected_cluster_id not in {c.cluster_id for c in clusters}:
                self.selected_cluster_id = ""
                self._render_evidence_empty("在左侧故障簇里选一条，查看它的处置依据卡。")
            else:
                self.select_cluster(self.selected_cluster_id)
        return clusters

    def _switch_view(self, index: int) -> None:
        """中栏视图切换走 320ms 动效（reduced-motion 时直接切换）。"""
        stack = self.window.cluster_stack
        switcher = getattr(self.window, "_animate_view_switch", None)
        if switcher is not None and stack.currentIndex() != index:
            switcher(stack.currentIndex(), index)
        else:
            stack.setCurrentIndex(index)

    # ---------------------------------------------------------------- 分页（任务 49）

    @property
    def page_clusters(self) -> List[DemoCluster]:
        clusters = getattr(self, "all_visible_clusters", [])
        start = self.current_page * self.page_size
        return clusters[start:start + self.page_size]

    @property
    def page_count(self) -> int:
        clusters = getattr(self, "all_visible_clusters", [])
        if not clusters:
            return 1
        return (len(clusters) + self.page_size - 1) // self.page_size

    def set_page_size(self, size: int) -> None:
        if size <= 0:
            raise ValueError(f"页大小必须为正：{size}")
        self.page_size = size
        self.current_page = min(self.current_page, self.page_count - 1)
        self._set_table_rows(self.page_clusters)

    def next_page(self) -> bool:
        if self.current_page + 1 >= self.page_count:
            return False
        self.current_page += 1
        self._set_table_rows(self.page_clusters)
        return True

    def prev_page(self) -> bool:
        if self.current_page <= 0:
            return False
        self.current_page -= 1
        self._set_table_rows(self.page_clusters)
        return True

    def _set_table_rows(self, rows: Sequence[DemoCluster]) -> None:
        self.window.cluster_model.set_rows(rows)
        self._update_page_label()

    def _update_page_label(self) -> None:
        label = getattr(self.window, "page_label", None)
        if label is not None:
            total = len(getattr(self, "all_visible_clusters", []))
            label.setText(f"第 {self.current_page + 1}/{self.page_count} 页 · 共 {total} 簇")

    # ---------------------------------------------------------------- 依据卡（右栏）

    def select_cluster(self, cluster_id: str) -> List[Any]:
        """选中故障簇 → 右栏渲染它的处置依据卡（每条结论带出处行号）。"""
        self.selected_cluster_id = cluster_id
        # 簇号 → 事实键：从真实簇列表里找（接口码含连字符，不靠切字符串猜）
        cluster = next((c for c in self.all_clusters() if c.cluster_id == cluster_id), None)
        if cluster is None:
            self._render_evidence_empty("该故障簇不在当前事实库里。")
            return []
        members = [
            f for f in self._facts
            if f"{f.interface_code}|{f.normalized_error_code}"
            == f"{cluster.interface_code}|{cluster.normalized_error_code}"
        ]
        if not members:
            self._render_evidence_empty("该故障簇没有可展示的事实。")
            return []
        hits = search_fused(
            self._facts,
            interface_code=cluster.interface_code,
            normalized_error_code=cluster.normalized_error_code,
            top_k=0,
            semantic_scorer=self.semantic_scorer,
        )
        key = f"{cluster.interface_code}|{cluster.normalized_error_code}"
        group_hits = [h for h in hits if group_key(h.fact) == key]
        cards = build_evidence_cards(group_hits, self._facts, top_k=5, degraded=self.degraded)
        self._render_cards(cards)
        return cards

    def _render_no_match(self) -> None:
        note = no_precedent_note()
        self._render_evidence_empty(f"{note['summary']}：{note['detail']}")

    def _render_evidence_empty(self, text: str) -> None:
        self.window._render_evidence([], text)
        self.window.evidence_header.setText("暂无结论")

    def _render_cards(self, cards: Sequence[EvidenceCard]) -> None:
        """依据卡渲染（带勾选框）：写回闸门按勾选启用（任务 11/48）。"""
        from PySide6.QtWidgets import QCheckBox, QFrame, QLabel, QVBoxLayout

        window = self.window
        layout = window.evidence_layout
        # 出处预览标签先摘出来保活（清屏会 deleteLater 布局里的 widget）
        preview = getattr(window, "source_preview_label", None)
        if preview is not None:
            preview.setParent(None)
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        layout.addStretch(1)

        # 键盘导航状态（任务 50）：结论帧列表 + 当前游标
        self.conclusion_frames: List[Any] = []
        self.conclusion_cursor = -1

        total = 0
        for card in cards:
            # 复发次数与时间跨度提示：「该类错误本月出现 N 次」/ 跨月给区间
            span_hint = self._recurrence_span_hint(card)
            for conclusion in card.conclusions:
                total += 1
                frame = QFrame()
                frame.setObjectName("panel")
                frame_layout = QVBoxLayout(frame)
                frame_layout.setContentsMargins(12, 10, 12, 10)
                frame_layout.setSpacing(6)

                check = QCheckBox()
                check.setObjectName(f"conclusionCheck-{conclusion.fact_id}")
                check.setChecked(conclusion.fact_id in self.checked_conclusions)
                check.toggled.connect(
                    lambda checked, fact_id=conclusion.fact_id: self._toggle_conclusion(fact_id, checked)
                )
                frame_layout.addWidget(check)

                text = QLabel(conclusion.conclusion)
                text.setWordWrap(True)
                text.setObjectName("conclusionText")
                frame_layout.addWidget(text)
                if span_hint:
                    frame_layout.addWidget(window._meta_row("layers", span_hint))
                frame_layout.addWidget(window._meta_row(
                    "clock", f"{conclusion.occurred_at} · {conclusion.handled_by}"))
                frame_layout.addWidget(window._meta_row(
                    "external-link",
                    f"出处 {conclusion.source_ref} · 第 {conclusion.source_line} 行"))
                frame_layout.addWidget(window._meta_row(
                    "receipt",
                    f"{conclusion.receipt_id or '无回执号（历史工单导入）'} · "
                    f"置信度 {conclusion.confidence:.2f} · 复发 {conclusion.recurrence_count} 次"))
                if card.attribution_pending:
                    frame_layout.addWidget(window._meta_row(
                        "triangle-alert", "归属待裁定：同一报文摘要命中多个接口码，不参与自动归簇"))
                if card.source_issues:
                    frame_layout.addWidget(window._meta_row(
                        "triangle-alert",
                        "出处失效：" + "；".join(issue["message"] for issue in card.source_issues)))

                action = window._make_source_button(conclusion)
                frame_layout.addWidget(action)
                layout.insertWidget(layout.count() - 1, frame)
                self.conclusion_frames.append((frame, conclusion))

        window.evidence_header.setText(f"待确认 {total} 条")
        self._update_writeback_gate()
        # 预览标签放回右栏底部（保持其当前可见性状态）
        if preview is not None:
            layout.addWidget(preview)
        # 渲染后默认选中第一条结论（键盘 Up/Down 从它起步）
        if self.conclusion_frames:
            self.move_conclusion_selection(0)

    @staticmethod
    def _recurrence_span_hint(card: EvidenceCard) -> str:
        """复发次数与时间跨度提示文案。"""
        first = (card.first_seen_at or "")[:10]
        last = (card.last_seen_at or "")[:10]
        count = card.recurrence_count
        if count <= 0:
            return ""
        if first and first == last:
            return f"该类错误 {first} 当天出现 {count} 次"
        if first and last and first[:7] == last[:7]:
            return f"该类错误本月（{first[:7]}）出现 {count} 次"
        if first and last:
            return f"该类错误累计出现 {count} 次（{first} 至 {last}）"
        return f"该类错误累计出现 {count} 次"

    def move_conclusion_selection(self, delta: Any) -> Optional[Any]:
        """键盘 Up/Down 切换结论：移动选中帧（焦点环 token 上色）并滚入视野。

        ``delta`` 为 0 时选中第一条；±1 相对当前游标移动；越界钳制不绕回。
        """
        if not getattr(self, "conclusion_frames", None):
            return None
        if delta == 0:
            self.conclusion_cursor = 0
        else:
            self.conclusion_cursor = max(
                0, min(len(self.conclusion_frames) - 1, self.conclusion_cursor + int(delta)),
            )
        self._paint_conclusion_selection()
        frame, conclusion = self.conclusion_frames[self.conclusion_cursor]
        try:
            frame.ensureVisible(0)
        except Exception:  # pragma: no cover - 离屏渲染兜底
            pass
        return conclusion

    def _paint_conclusion_selection(self) -> None:
        """选中帧上焦点环（token 取色，代码零裸色值）；其余帧还原。"""
        from ifh.ui.theme import load_tokens, token_value

        ns = load_tokens(self.window.mode)
        focus_color = token_value(ns, "color.border.focus")
        for index, (frame, _conclusion) in enumerate(self.conclusion_frames):
            if index == self.conclusion_cursor:
                frame.setProperty("conclusionSelected", True)
                frame.setStyleSheet(
                    f"QFrame#{frame.objectName() or 'panel'},"
                    f" QFrame[conclusionSelected=\"true\"] {{ border: 2px solid {focus_color}; }}"
                )
            else:
                frame.setProperty("conclusionSelected", False)
                frame.setStyleSheet("")
            frame.style().unpolish(frame)
            frame.style().polish(frame)

    def clear_conclusion_selection(self) -> None:
        """收起面板时清空结论选中态。"""
        self.conclusion_cursor = -1
        for frame, _conclusion in getattr(self, "conclusion_frames", []):
            frame.setProperty("conclusionSelected", False)
            frame.setStyleSheet("")
            frame.style().unpolish(frame)
            frame.style().polish(frame)

    def _toggle_conclusion(self, fact_id: str, checked: bool) -> None:
        """逐条勾选结论：写回闸门按勾选启用。"""
        if checked and fact_id not in self.checked_conclusions:
            self.checked_conclusions.append(fact_id)
        elif not checked and fact_id in self.checked_conclusions:
            self.checked_conclusions.remove(fact_id)
        self._update_writeback_gate()

    def _update_writeback_gate(self) -> None:
        window = self.window
        if self.degraded:
            window.writeback_button.setEnabled(False)
            window.writeback_button.setToolTip(
                f"写回已禁用：{self.degraded_reason or '模型不可达，已降级为精确错误码匹配'}")
            return
        if self.checked_conclusions:
            window.writeback_button.setEnabled(True)
            window.writeback_button.setToolTip(
                f"已勾选 {len(self.checked_conclusions)} 条结论，Ctrl+Enter 或点击写回 ITSM")
        else:
            window.writeback_button.setEnabled(False)
            window.writeback_button.setToolTip("写回已禁用：未勾选任何结论")

    # ---------------------------------------------------------------- 出处回指（任务 50）

    def open_source(self, source_ref: str, source_line: int,
                    search_dirs: Optional[Sequence[Any]] = None) -> Any:
        """点回原始记录：定位源文件行并给脱敏预览（R1）。"""
        from pathlib import Path

        dirs = [Path(p) for p in (search_dirs or [])]
        return lookup_source_line(source_ref, source_line, search_dirs=dirs)

    def show_source_preview(self, conclusion: Any) -> Any:
        """「点回原始记录」按钮的落点：回指源行并把脱敏预览显示在右栏底部。

        出处失效时显式降级显示失效原因（查得到但点不回去不装看得见）。
        """
        lookup = self.open_source(conclusion.source_ref, conclusion.source_line,
                                  search_dirs=self.source_search_dirs)
        label = getattr(self.window, "source_preview_label", None)
        if label is None:
            return lookup
        if lookup.found and not lookup.failure_code:
            label.setText(f"出处预览 · {lookup.source_ref} 第 {lookup.source_line} 行：{lookup.preview}")
        else:
            label.setText(f"出处失效 · {lookup.failure_code}：{lookup.failure_message}")
        label.setVisible(True)
        return lookup

    # ---------------------------------------------------------------- 写回闸门（任务 11 接线）

    def request_writeback(self) -> Dict[str, Any]:
        """写回请求：未勾选/降级时拒绝（零出站口径在协调器里守）。"""
        if self.degraded:
            return {"ok": False, "error_code": "WRITEBACK_DEGRADED",
                    "message": f"写回已禁用：{self.degraded_reason or '模型不可达'}"}
        if not self.checked_conclusions:
            return {"ok": False, "error_code": "WRITEBACK_NOT_CONFIRMED",
                    "message": "未勾选任何结论：写回按钮禁用口径"}
        if self.writeback_handler is None:
            return {"ok": False, "error_code": "WRITEBACK_NOT_WIRED",
                    "message": "写回处理器未接线（桌面入口 run() 负责注入主路径协调器）"}
        return dict(self.writeback_handler(list(self.checked_conclusions)))

    # ---------------------------------------------------------------- 导出（任务 49）

    def export_current_page(self, path: Any) -> Any:
        """导出当前页故障簇为 CSV：与台账导出共用同一写入器（write_csv_table）。"""
        from ifh.engine.evidence import write_csv_table

        header = ["故障簇", "接口码", "归一错误码", "复发次数", "最近出现", "状态"]
        rows = [
            [c.cluster_name, c.interface_code, c.normalized_error_code,
             c.recurrence_count, c.last_seen_at, c.state]
            for c in self.page_clusters
        ]
        return write_csv_table(path, header, rows)

    # ---------------------------------------------------------------- 状态灯与降级（任务 51）

    def set_collect_state(self, state: str, *, reason: str = "") -> None:
        """采集状态灯三态 + 批次徽标同步（没采到 ≠ 没发生）。

        采集中断态含原因（状态灯/徽标 tooltip）与重试入口（顶栏「立即采集」
        按钮 tooltip 变为「重试采集：原因」）；凭据失效报「凭据无效」而非
        「无历史」（R8）；中断期间依据卡禁显「首次出现」。
        """
        window = self.window
        variant = {
            CollectState.COLLECTED.value: "badgeSuccess",
            CollectState.INTERRUPTED.value: "badgeDanger",
            CollectState.NOT_COLLECTED.value: "badgeInfo",
        }.get(state, "badgeInfo")

        display = state
        if state == CollectState.INTERRUPTED.value:
            # R8：凭据失效报「凭据无效」，不得报成「无历史」
            if "凭据" in reason or "AUTH" in reason.upper() or "CREDENTIAL" in reason.upper():
                display = "凭据无效"

        window.status_light.setText(display)
        window.status_light.setProperty("variant", variant)
        window.batch_state_badge.setText(display)
        window.batch_state_badge.setProperty("variant", variant)
        for widget in (window.status_light, window.batch_state_badge):
            widget.style().unpolish(widget)
            widget.style().polish(widget)

        if state == CollectState.INTERRUPTED.value:
            # 原因 + 重试入口
            window.status_light.setToolTip(reason or "采集中断（未给原因）")
            window.batch_state_badge.setToolTip(reason or "采集中断（未给原因）")
            window.collect_button.setToolTip(f"重试采集：{reason or '采集中断'}")
            window.collect_button.setEnabled(True)
            # 中断禁显「首次出现」：没采全 ≠ 没发生（R8）
            self._render_evidence_empty("本次未采全，无法判断是不是首次出现。")
        else:
            window.status_light.setToolTip("")
            window.batch_state_badge.setToolTip("")
            window.collect_button.setToolTip("从投递目录采集当日错误流水")

    def set_degraded(self, degraded: bool, reason: str = "") -> None:
        """模型不可达降级：顶部黄条明示 + 写回禁用并说明原因。"""
        self.degraded = degraded
        self.degraded_reason = reason
        window = self.window
        window.degraded_banner.setVisible(degraded)
        if degraded:
            window.degraded_banner.setProperty("variant", "warning")
        self._update_writeback_gate()

    # ---------------------------------------------------------------- 批次列表（左栏）

    def refresh_batches(self) -> None:
        """左栏采集批次：证据库 fault_batches 优先，无库时从业余事实派生。"""
        batches: List[DemoBatch] = []
        if self.store is not None:
            for row in self.store.fetch_batches():
                batches.append(DemoBatch(
                    batch_date=row["batch_date"] or "未知批次",
                    source=f"{row['source_kind']} · {row['source_ref']}",
                    rows=row["total_rows"],
                    collected=row["collected"],
                    failures=row["failures"],
                    collect_state=row["collect_state"],
                    note=row["interrupt_reason"],
                ))
        if not batches:
            by_batch: Dict[str, List[FaultFact]] = {}
            for fact in self._facts:
                by_batch.setdefault(fact.batch_date or "未分批", []).append(fact)
            for batch_date, members in sorted(by_batch.items(), reverse=True):
                kinds = sorted({m.source_kind for m in members})
                batches.append(DemoBatch(
                    batch_date=batch_date,
                    source=" · ".join(kinds),
                    rows=len(members),
                    collected=len(members),
                    failures=0,
                    collect_state=CollectState.COLLECTED.value,
                ))
        self.window.batch_model.set_rows(batches)
        collected = sum(b.collected for b in batches)
        failures = sum(b.failures for b in batches)
        self.window.batch_footer.setText(f"累计 {collected} 条 · 失败 {failures} 行")

    # ---------------------------------------------------------------- 运行摘要（状态栏）

    def set_status(self, text: str) -> None:
        self.window.status_message.setText(text)
