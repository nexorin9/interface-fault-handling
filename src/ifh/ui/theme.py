"""令牌装载与 QSS 渲染。

`theme.qss` 是模板：`{{...}}` 占位符全部由本模块从
`design-system/default/tokens.json` 注入。QSS 不支持 CSS 变量，这是桌面端
「令牌先行」的唯一可行落法——改配色只改 tokens.json，不动样式表。

对外三件事：

    load_tokens()          读令牌并按模式（浅色 / 深色）摊平成命名空间
    render_qss()           把命名空间注入模板，得到可交给 QApplication 的样式表
    apply_motion_policy()  「关闭动效」时剥掉全部 transition 声明（等价于
                           Web 端的 prefers-reduced-motion: reduce）

硬约束见 `uis/UI_BASELINE.md`；选型依据见 `docs/ui-stack.md`。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_TOKENS_PATH = PROJECT_ROOT / "design-system" / "default" / "tokens.json"
DEFAULT_TEMPLATE_PATH = PROJECT_ROOT / "theme.qss"

PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.\-]+)\s*\}\}")

#: 允许出现动效的位置（基线：动效不超过三处）与各自对应的时长令牌。
#: Qt 的 QSS 不支持 `transition` 属性（本机 PySide6 会报 Unknown property），
#: 所以动效一律走代码内 QPropertyAnimation，时长从令牌里取。
MOTION_PLACES = {
    "control": "motion.fast",       # 按钮、开关、勾选
    "row_hover": "motion.fast",     # 故障簇行悬停高亮
    "panel": "motion.panel",        # 依据卡展开 / 收起
    "view_switch": "motion.route",  # 主窗口视图切换
}

#: 渲染前必须存在的语义色路径（少一条就说明令牌被改坏了，启动即报错）
REQUIRED_COLOR_PATHS: Sequence[str] = (
    "color.bg.canvas",
    "color.bg.surface",
    "color.bg.surface_alt",
    "color.border.default",
    "color.border.strong",
    "color.text.primary",
    "color.text.secondary",
    "color.text.muted",
    "color.text.inverse",
    "color.primary.base",
    "color.primary.strong",
    "color.primary.soft",
    "color.primary.on",
    "color.semantic.success",
    "color.semantic.warning",
    "color.semantic.danger",
    "color.semantic.info",
    "color.semantic.neutral",
    "color.state.hover",
    "color.state.selected",
    "color.state.focus_ring",
    "color.state.disabled_bg",
    "color.state.disabled_fg",
)

#: 令牌路径 → CSS 自定义属性名的前缀映射（导出的 tokens.css 用）
_CSS_PREFIX = {
    "color": "color",
    "font.family": "font",
    "font.size": "text",
    "font.weight": "font-weight",
    "font.line_height": "line-height",
    "space": "space",
    "radius": "radius",
    "shadow": "shadow",
    "motion.fast": "dur-1",
    "motion.base": "dur-2",
    "motion.panel": "dur-3",
    "motion.route": "dur-4",
    "size": "size",
    "focus": "focus",
}


class TokenError(RuntimeError):
    """令牌缺失或结构不合法。启动期直接抛出，不允许静默退回默认值。"""


# --------------------------------------------------------------------------- 读取


def load_tokens(
    mode: str = "light",
    path: Optional[Path] = None,
) -> Dict[str, Any]:
    """读取令牌文件并按配色模式摊平成命名空间。

    返回的命名空间可以直接按点号路径取值，例如 ``ns["color"]["bg"]["canvas"]``，
    也可以用 `token_value(ns, "color.bg.canvas")`。
    """
    tokens_path = Path(path) if path else DEFAULT_TOKENS_PATH
    if not tokens_path.is_file():
        raise TokenError(f"令牌文件不存在：{tokens_path}")
    try:
        raw = json.loads(tokens_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:  # 令牌坏了必须显式失败
        raise TokenError(f"令牌文件不是合法 JSON：{tokens_path}（{exc}）") from exc

    palettes = raw.get("palette") or {}
    if mode not in palettes:
        raise TokenError(
            f"令牌里没有配色模式 {mode!r}，可用模式：{sorted(palettes)}"
        )

    namespace: Dict[str, Any] = {
        key: value for key, value in raw.items() if key != "palette"
    }
    namespace["color"] = palettes[mode]["color"]
    namespace["mode"] = mode

    missing = [p for p in REQUIRED_COLOR_PATHS if token_value(namespace, p) is None]
    if missing:
        raise TokenError(f"令牌缺少必需项：{missing}")
    return namespace


def token_value(namespace: Dict[str, Any], path: str) -> Any:
    """按点号路径取令牌值；取不到返回 None。"""
    node: Any = namespace
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


# --------------------------------------------------------------------------- 字体


def resolve_font_family(stack: Iterable[str]) -> str:
    """从字体栈里挑一个本机确实装了的字族。

    Qt 的 `font-family` 不接受整条 CSS 字体栈，取一个真实存在的字族最稳。
    找不到就用平台兜底（Windows 微软雅黑 / macOS 苹方 / 其它取栈首项）。
    """
    families = [f.strip() for f in stack if isinstance(f, str) and f.strip()]
    if not families:
        return "sans-serif"

    try:  # 有 Qt 环境时按已安装字族挑，避免落到不存在的字体
        from PySide6.QtGui import QFontDatabase, QGuiApplication

        if QGuiApplication.instance() is not None:
            installed = set(QFontDatabase.families())
            for family in families:
                if family in installed:
                    return family
    except Exception:  # 没有 Qt / 没有 QApplication 时不阻塞令牌渲染
        pass

    if sys.platform == "win32":
        fallback = "Microsoft YaHei"
    elif sys.platform == "darwin":
        fallback = "PingFang SC"
    else:
        fallback = families[0]
    return fallback


def _format_qss_value(path: str, value: Any) -> str:
    """把令牌值转成能写进 QSS 的字符串。"""
    if isinstance(value, (list, tuple)):
        if path.startswith("font.family."):
            resolved = resolve_font_family(value)
        else:
            resolved = ", ".join(str(v) for v in value)
    elif isinstance(value, bool):
        resolved = str(value).lower()
    else:
        resolved = str(value)
    # 含空格的字族名要加引号，否则 QSS 解析器只认到第一个词
    if path.startswith("font.family.") and " " in resolved and '"' not in resolved:
        resolved = f'"{resolved}"'
    return resolved


# --------------------------------------------------------------------------- 渲染


def render_qss(
    namespace: Dict[str, Any],
    template_path: Optional[Path] = None,
) -> str:
    """把令牌注入 QSS 模板。

    任何一个占位符取不到值都抛 `TokenError` 并列出缺哪几条，
    不允许把占位符原样留在样式表里（那会让控件退回 Qt 默认样式）。
    """
    template_file = Path(template_path) if template_path else DEFAULT_TEMPLATE_PATH
    if not template_file.is_file():
        raise TokenError(f"样式表模板不存在：{template_file}")
    template = template_file.read_text(encoding="utf-8")

    missing: List[str] = []

    def _replace(match: "re.Match[str]") -> str:
        path = match.group(1)
        value = token_value(namespace, path)
        if value is None:
            missing.append(path)
            return match.group(0)
        return _format_qss_value(path, value)

    rendered = PLACEHOLDER_RE.sub(_replace, template)
    if missing:
        raise TokenError(f"样式表引用了不存在的令牌：{sorted(set(missing))}")
    return rendered


def motion_plan(
    enabled: bool = True,
    namespace: Optional[Dict[str, Any]] = None,
) -> Dict[str, int]:
    """动效计划：各动效位置该用多少毫秒。

    Web 端用 `prefers-reduced-motion: reduce` 表达「关闭动效」，Qt 没有该媒体查询，
    本项目用设置项「关闭动效」驱动：关掉后所有时长归 0，界面状态照常切换，
    只是不再有过渡动画（等价于基线要求的降级路径）。

        plan = motion_plan(enabled=False)
        QPropertyAnimation(self, b"maximumHeight", self).setDuration(plan["panel"])
    """
    ns = namespace if namespace is not None else load_tokens()
    plan: Dict[str, int] = {}
    for place, token_path in MOTION_PLACES.items():
        raw = token_value(ns, token_path)
        ms = int(re.sub(r"\D", "", str(raw)) or 0)
        plan[place] = ms if enabled else 0
    return plan


def stylesheet(
    mode: str = "light",
    tokens_path: Optional[Path] = None,
    template_path: Optional[Path] = None,
) -> str:
    """一步拿到可交给 `QApplication.setStyleSheet()` 的样式表。"""
    namespace = load_tokens(mode=mode, path=tokens_path)
    return render_qss(namespace, template_path=template_path)


# --------------------------------------------------------------------------- 导出


def _flatten_leaves(node: Any, prefix: str = "") -> Iterable[tuple]:
    if isinstance(node, dict):
        for key, value in node.items():
            child = f"{prefix}.{key}" if prefix else str(key)
            yield from _flatten_leaves(value, child)
    else:
        yield prefix, node


def _css_name(path: str) -> Optional[str]:
    """令牌路径 → CSS 自定义属性名。

    CSS 自定义属性名里不能出现点号，点号与下划线一律折成连字符
    （`color.state.disabled_bg` → `--color-state-disabled-bg`）。
    """
    for prefix, name in _CSS_PREFIX.items():
        if path == prefix:
            return f"--{name}"
        if path.startswith(prefix + "."):
            rest = path[len(prefix) + 1 :]
            return f"--{name}-{rest.replace('_', '-').replace('.', '-')}"
    return None


def render_css(namespace: Dict[str, Any]) -> str:
    """把命名空间导出成 CSS 自定义属性（对照用，非 QSS 加载路径）。"""
    lines = [
        "/* 接口故障处置系统 · 设计令牌（CSS 对照导出）",
        "/* 由 src/ifh/ui/theme.py::render_css 从 design-system/default/tokens.json 生成",
        "/* 请勿手改：改令牌改 tokens.json，然后重新导出 */",
        "",
        ":root {",
    ]
    for path, value in sorted(_flatten_leaves(namespace)):
        if path.startswith(("meta.", "palette.")):
            continue
        name = _css_name(path)
        if name is None:
            continue
        if isinstance(value, (list, tuple)):
            text = ", ".join(f'"{v}"' if " " in str(v) else str(v) for v in value)
        elif isinstance(value, bool):
            text = str(value).lower()
        else:
            text = str(value)
        lines.append(f"  {name}: {text};")
    lines.append("}")
    return "\n".join(lines) + "\n"
