"""动效层（任务 52）：只三处动效 + reduced-motion 降级。

基线（``uis/UI_BASELINE.md``）要求动效克制——超过三处就是装饰。本模块只实现
三处，且每处时长走 ``theme.motion_plan``：

1. **按钮按下 1px 偏移**（``control``，120ms）：按下时控件下移 1px 再回弹，
   给「按下去了」的物理反馈；
2. **面板进出 240ms**（``panel``）：依据卡面板展开/收起的高度过渡；
3. **视图切换 320ms**（``view_switch``）：中栏表格 ↔ 空/错覆盖页的淡入切换。

**reduced-motion 降级**：设置项「关闭动效」开启后 ``motion_plan(enabled=False)``
把全部时长归 0——界面状态照常切换，只是不再有过渡动画（等价 Web 端
``prefers-reduced-motion: reduce``）。本模块所有函数都接受 ``plan``，时长为 0 时
立即落到终态，不创建动画对象。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from PySide6.QtCore import QPropertyAnimation, QEasingCurve, QPoint, QTimer
from PySide6.QtWidgets import QGraphicsOpacityEffect, QStackedWidget, QWidget

from ifh.ui.theme import motion_plan


def default_plan(reduced: bool = False) -> Dict[str, int]:
    """当前动效计划（reduced=True 时全部归 0）。"""
    return motion_plan(enabled=not reduced)


def animate_button_press(button: QWidget, plan: Optional[Dict[str, int]] = None) -> None:
    """按钮按下 1px 偏移（control 动效）。

    接 ``pressed``/``released``：按下下移 1px、松开回弹；时长 0 时立即回弹
    （视觉上无偏移，状态照常）。重复调用幂等（先断开旧连接）。
    """
    plan = plan if plan is not None else default_plan()
    duration = plan.get("control", 120)

    # 幂等：清掉旧连接再挂新连接（无连接时跳过，避免 disconnect 告警）
    try:
        if button.receivers(button.pressed) > 0:
            button.pressed.disconnect()
        if button.receivers(button.released) > 0:
            button.released.disconnect()
    except (TypeError, RuntimeError, AttributeError):
        pass

    origin = button.pos()

    def _on_pressed() -> None:
        if duration <= 0:
            button.move(origin)  # 降级：不动
            return
        anim = QPropertyAnimation(button, b"pos", button)
        anim.setDuration(duration)
        anim.setStartValue(origin)
        anim.setEndValue(origin + QPoint(0, 1))
        anim.setEasingCurve(QEasingCurve.InOutQuad)
        anim.start()
        button._motion_anim = anim  # 持有引用防 GC

    def _on_released() -> None:
        if duration <= 0:
            button.move(origin)
            return
        anim = QPropertyAnimation(button, b"pos", button)
        anim.setDuration(duration)
        anim.setStartValue(button.pos())
        anim.setEndValue(origin)
        anim.setEasingCurve(QEasingCurve.OutQuad)
        anim.finished.connect(lambda: button.move(origin))  # 兜底回原位
        anim.start()
        button._motion_anim = anim

    button.pressed.connect(_on_pressed)
    button.released.connect(_on_released)


def animate_panel(widget: QWidget, show: bool, plan: Optional[Dict[str, int]] = None) -> None:
    """面板进出 240ms（panel 动效）：高度展开/收起过渡。

    时长 0 时立即 ``setVisible(show)``（降级，状态照常）。
    """
    plan = plan if plan is not None else default_plan()
    duration = plan.get("panel", 240)

    if duration <= 0:
        widget.setVisible(show)
        return

    if show:
        widget.setVisible(True)
        widget.setMaximumHeight(0)
        target = widget.sizeHint().height()
        anim = QPropertyAnimation(widget, b"maximumHeight", widget)
        anim.setDuration(duration)
        anim.setStartValue(0)
        anim.setEndValue(max(target, 1))
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.finished.connect(lambda: widget.setMaximumHeight(16777215))  # 解除上限
        anim.start()
    else:
        anim = QPropertyAnimation(widget, b"maximumHeight", widget)
        anim.setDuration(duration)
        anim.setStartValue(widget.height())
        anim.setEndValue(0)
        anim.setEasingCurve(QEasingCurve.InCubic)
        anim.finished.connect(lambda: widget.setVisible(False))
        anim.start()
    widget._motion_anim = anim


def animate_view_switch(
    stack: QStackedWidget,
    from_index: int,
    to_index: int,
    plan: Optional[Dict[str, int]] = None,
) -> None:
    """视图切换 320ms（view_switch 动效）：旧页淡出、新页淡入。

    时长 0 时直接 ``setCurrentIndex``（降级，状态照常）。
    """
    plan = plan if plan is not None else default_plan()
    duration = plan.get("view_switch", 320)

    if duration <= 0 or from_index == to_index:
        stack.setCurrentIndex(to_index)
        return

    old_widget = stack.widget(from_index)
    new_widget = stack.widget(to_index)
    if old_widget is None or new_widget is None:
        stack.setCurrentIndex(to_index)
        return

    # 新页立即就位并淡入
    stack.setCurrentIndex(to_index)
    new_effect = QGraphicsOpacityEffect(new_widget)
    new_widget.setGraphicsEffect(new_effect)
    fade_in = QPropertyAnimation(new_effect, b"opacity", new_widget)
    fade_in.setDuration(duration)
    fade_in.setStartValue(0.0)
    fade_in.setEndValue(1.0)
    fade_in.setEasingCurve(QEasingCurve.OutCubic)
    fade_in.finished.connect(lambda: new_widget.setGraphicsEffect(None))
    fade_in.start()

    # 旧页淡出（若它不是当前页则直接隐藏）
    if old_widget is not new_widget:
        old_effect = QGraphicsOpacityEffect(old_widget)
        old_widget.setGraphicsEffect(old_effect)
        fade_out = QPropertyAnimation(old_effect, b"opacity", old_widget)
        fade_out.setDuration(duration)
        fade_out.setStartValue(1.0)
        fade_out.setEndValue(0.0)
        fade_out.finished.connect(lambda: old_widget.setGraphicsEffect(None))
        fade_out.start()

    stack._motion_anim = fade_in


def apply_motion_reduced(window: Any, reduced: bool, plan: Optional[Dict[str, int]] = None) -> None:
    """把「关闭动效」设置应用到窗口：更新动效计划 + 重挂三处动效。

    ``window`` 需有 ``motion_reduced`` 属性与三处动效的可重挂入口
    （``MainWindow.attach_motion``）；本函数只切计划，动画对象在时长 0 时
    不创建（降级语义由各 animate_* 函数保证）。
    """
    window.motion_reduced = reduced
    window.motion_plan = plan if plan is not None else default_plan(reduced)
    attach = getattr(window, "attach_motion", None)
    if attach is not None:
        attach(window.motion_plan)