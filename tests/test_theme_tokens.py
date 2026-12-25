"""令牌层自检：配色、字号、栅格、七态与降级都要能被规则验证。

依据：`uis/UI_BASELINE.md`（令牌先行 / 一屏一个主角 / 七态齐备 / WCAG 对比度）。

这些断言不是「跑得过就算」的风格检查，而是把基线里可判定的条款钉死：
令牌缺项、样式表出现裸色值、控件没覆盖到、焦点态缺失、关动效没生效、
对比度不达标 —— 任何一条都让测试红。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from ifh.ui.theme import (
    DEFAULT_TOKENS_PATH,
    DEFAULT_TEMPLATE_PATH,
    TokenError,
    load_tokens,
    motion_plan,
    render_css,
    render_qss,
    token_value,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TOKENS_JSON = PROJECT_ROOT / "design-system" / "default" / "tokens.json"
TOKENS_CSS = PROJECT_ROOT / "design-system" / "default" / "tokens.css"
THEME_QSS = PROJECT_ROOT / "theme.qss"

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
QCLASS_RE = re.compile(r"\bQ[A-Z][A-Za-z]+\b")
PLACEHOLDER_RE = re.compile(r"\{\{\s*[A-Za-z0-9_.\-]+\s*\}\}")

#: QSS 里必须出现的交互控件（基线第八节要求覆盖 10 类以上）
REQUIRED_QCLASSES = (
    "QMainWindow",
    "QWidget",
    "QPushButton",
    "QToolButton",
    "QLineEdit",
    "QComboBox",
    "QCheckBox",
    "QRadioButton",
    "QTableView",
    "QHeaderView",
    "QTreeView",
    "QListView",
    "QTextBrowser",
    "QTabWidget",
    "QTabBar",
    "QStatusBar",
    "QToolBar",
    "QMenu",
    "QToolTip",
    "QProgressBar",
    "QScrollBar",
    "QSplitter",
    "QGroupBox",
    "QLabel",
    "QFrame",
    "QMessageBox",
)


# ------------------------------------------------------------------ 辅助函数


def _relative_luminance(color: str) -> float:
    value = color.lstrip("#")
    channels = [int(value[i : i + 2], 16) / 255 for i in (0, 2, 4)]

    def _linear(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (_linear(c) for c in channels)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(fg: str, bg: str) -> float:
    a, b = _relative_luminance(fg), _relative_luminance(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def _color(ns: dict, path: str) -> str:
    value = token_value(ns, path)
    assert value is not None, f"令牌缺 {path}"
    return value


# ------------------------------------------------------------------ 令牌文件


def test_tokens_json_is_valid_and_carries_both_modes():
    raw = json.loads(TOKENS_JSON.read_text(encoding="utf-8"))
    assert set(raw["palette"]) == {"light", "dark"}
    assert raw["meta"]["baseline"] == "uis/UI_BASELINE.md"
    assert raw["meta"]["default_mode"] in raw["palette"]


def test_light_and_dark_palettes_expose_identical_paths():
    """两套配色必须路径一一对应，否则切主题时 QSS 会引用到不存在的令牌。"""
    raw = json.loads(TOKENS_JSON.read_text(encoding="utf-8"))

    def _paths(node: dict, prefix: str = "") -> set:
        out = set()
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                out |= _paths(value, path)
            else:
                out.add(path)
        return out

    light = _paths(raw["palette"]["light"]["color"])
    dark = _paths(raw["palette"]["dark"]["color"])
    assert light == dark, f"两套配色路径不一致：{light ^ dark}"


def test_semantic_four_colors_present():
    ns = load_tokens("light")
    for name in ("success", "warning", "danger", "info"):
        assert _color(ns, f"color.semantic.{name}")
        assert _color(ns, f"color.semantic.{name}_soft")


def test_type_scale_and_spacing_follow_baseline():
    ns = load_tokens("light")
    sizes = [token_value(ns, f"font.size.{k}") for k in ("2xs", "xs", "sm", "base", "lg", "xl", "2xl", "3xl")]
    assert all(s.endswith("px") for s in sizes)
    assert sizes == sorted(sizes, key=lambda s: int(re.sub(r"\D", "", s)))
    # 4 为基数、8 为主格
    spaces = [token_value(ns, f"space.{k}") for k in ("1", "2", "3", "4", "5", "6", "8", "10")]
    px = [int(re.sub(r"\D", "", s)) for s in spaces]
    assert all(v % 4 == 0 for v in px)
    assert px == sorted(px)


def test_font_stack_is_chinese_system_fonts_without_webfont():
    ns = load_tokens("light")
    sans = token_value(ns, "font.family.sans")
    assert any("PingFang" in f or "YaHei" in f or "Source Han" in f for f in sans)
    assert not any("http" in f.lower() for f in sans)
    # 生成器默认的西文科技字体不得残留
    assert not any("Orbitron" in f for f in sans + token_value(ns, "font.family.mono"))


def test_motion_has_exactly_four_duration_steps():
    ns = load_tokens("light")
    durations = {
        token_value(ns, "motion.fast"),
        token_value(ns, "motion.base"),
        token_value(ns, "motion.panel"),
        token_value(ns, "motion.route"),
    }
    assert durations == {"120ms", "180ms", "240ms", "320ms"}
    assert "prefers-reduced-motion" in token_value(ns, "motion.reduced_motion.web_equivalent")


# ------------------------------------------------------------------ 对比度


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_text_contrast_meets_wcag(mode):
    ns = load_tokens(mode)
    assert _contrast(_color(ns, "color.text.primary"), _color(ns, "color.bg.surface")) >= 4.5
    assert _contrast(_color(ns, "color.text.primary"), _color(ns, "color.bg.canvas")) >= 4.5
    assert _contrast(_color(ns, "color.text.secondary"), _color(ns, "color.bg.surface")) >= 4.5
    # 主按钮文字
    assert _contrast(_color(ns, "color.primary.on"), _color(ns, "color.primary.strong")) >= 4.5
    # 焦点环对相邻底色 ≥ 3:1（WCAG 1.4.11）
    assert _contrast(_color(ns, "color.state.focus_ring"), _color(ns, "color.bg.surface")) >= 3.0


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_semantic_badges_meet_wcag(mode):
    ns = load_tokens(mode)
    for name in ("success", "warning", "danger", "info"):
        ratio = _contrast(
            _color(ns, f"color.semantic.{name}"), _color(ns, f"color.semantic.{name}_soft")
        )
        assert ratio >= 4.5, f"{mode}/{name} 徽标对比度 {ratio:.2f} < 4.5"


# ------------------------------------------------------------------ 样式表


def test_theme_template_has_no_bare_color_literals():
    """模板里除令牌占位符外不得出现裸色值（基线第一条）。"""
    text = THEME_QSS.read_text(encoding="utf-8")
    stripped = PLACEHOLDER_RE.sub("", text)
    assert not HEX_RE.search(stripped), f"模板里出现裸色值：{HEX_RE.findall(stripped)}"


def test_theme_module_has_no_bare_color_literals():
    text = (PROJECT_ROOT / "src" / "ifh" / "ui" / "theme.py").read_text(encoding="utf-8")
    assert not HEX_RE.search(text), "令牌渲染代码里不得写死颜色"


def test_rendered_qss_resolves_every_placeholder():
    ns = load_tokens("light")
    rendered = render_qss(ns)
    assert "{{" not in rendered
    assert len(rendered) > 3000


def test_rendered_qss_covers_required_widget_classes():
    rendered = render_qss(load_tokens("light"))
    present = set(QCLASS_RE.findall(rendered))
    missing = [c for c in REQUIRED_QCLASSES if c not in present]
    assert not missing, f"样式表没覆盖：{missing}"
    assert len(present) >= 10


def test_seven_states_are_present():
    """默认 / 悬停 / 按下 / 焦点可见 / 禁用 / 加载 / 空与错，一个都不能少。"""
    rendered = render_qss(load_tokens("light"))
    for pseudo in (":hover", ":pressed", ":focus", ":disabled"):
        assert pseudo in rendered, f"缺 {pseudo} 态"
    assert '[state="loading"]' in rendered, "缺加载态"
    assert '[variant="empty"]' in rendered, "缺空态"
    assert '[variant="error"]' in rendered, "缺错态"


def test_motion_plan_follows_tokens_and_can_be_switched_off():
    """动效时长来自令牌；「关闭动效」后全部归 0（等价 prefers-reduced-motion）。"""
    plan = motion_plan(enabled=True)
    assert plan["control"] == 120
    assert plan["row_hover"] == 120
    assert plan["panel"] == 240
    assert plan["view_switch"] == 320
    off = motion_plan(enabled=False)
    assert set(off.values()) == {0}


def test_theme_qss_uses_no_css_only_properties():
    """Qt 的 QSS 只认自己那套属性；这些是 Web 专有，写进去 Qt 会打印
    Unknown property，样式表等于半失效。"""
    css_only = (
        "transition",
        "transform",
        "animation",
        "box-shadow",
        "text-shadow",
        "filter",
        "backdrop-filter",
        "clip-path",
        "var(",
        "calc(",
    )
    text = THEME_QSS.read_text(encoding="utf-8")
    # 只看规则体（去掉注释），注释里提到这些词不算
    body = "\n".join(
        line for line in text.splitlines() if not line.strip().startswith(("*", "/*", "//"))
    )
    for prop in css_only:
        assert prop not in body, f"QSS 里出现 Qt 不支持的属性：{prop}"


def test_both_modes_render():
    for mode in ("light", "dark"):
        rendered = render_qss(load_tokens(mode))
        assert "{{" not in rendered


def test_tokens_css_matches_generated_export():
    """tokens.css 是对照导出，必须与令牌真源同步，不能手改漂移。"""
    expected = render_css(load_tokens("light"))
    assert TOKENS_CSS.read_text(encoding="utf-8") == expected


def test_missing_token_raises_instead_of_silent_default():
    ns = load_tokens("light")
    ns["color"]["bg"]["canvas"] = None
    with pytest.raises(TokenError):
        render_qss(ns)


def test_unknown_mode_raises():
    with pytest.raises(TokenError):
        load_tokens("sepia")


def test_token_paths_resolve():
    ns = load_tokens("light")
    assert token_value(ns, "color.bg.canvas")
    assert token_value(ns, "no.such.path") is None
