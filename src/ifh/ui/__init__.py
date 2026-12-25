"""桌面界面层：令牌装载与 Qt 外观。

本轮（任务 2）只落令牌层——`theme.py` 负责把 `design-system/default/tokens.json`
注入 `theme.qss` 模板。窗口骨架与七态演示由任务 3 承接。

    from ifh.ui.theme import stylesheet
    app.setStyleSheet(stylesheet())
"""

from .theme import (
    DEFAULT_TOKENS_PATH,
    DEFAULT_TEMPLATE_PATH,
    MOTION_PLACES,
    TokenError,
    load_tokens,
    motion_plan,
    render_css,
    render_qss,
    resolve_font_family,
    stylesheet,
    token_value,
)

__all__ = [
    "DEFAULT_TOKENS_PATH",
    "DEFAULT_TEMPLATE_PATH",
    "MOTION_PLACES",
    "TokenError",
    "load_tokens",
    "motion_plan",
    "render_css",
    "render_qss",
    "resolve_font_family",
    "stylesheet",
    "token_value",
]
