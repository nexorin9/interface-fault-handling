"""Lucide SVG 图标装载（桌面端图标唯一来源）。

两条纪律：

1. **图标必须来自图标库，不能用 emoji 顶替**（`uis/UI_BASELINE.md` 第五条）。
   本项目用 Lucide 的 24×24 线性图标，落在 `resources/icons/`。
2. **颜色只有一个真源**。Lucide 源文件写 `stroke="currentColor"`，而 Qt 的
   SVG 渲染器不认 CSS 的 `currentColor`，所以本模块在装载时把它换成**从令牌
   取到的**颜色——于是代码里依然不出现任何裸色值，改配色只改 tokens.json。

    资源文件  resources/icons/<name>.svg
        ↓  icons.py 把 currentColor 替换成令牌色
    QIcon   →  按钮图标（图标 + 文字并排，中间留 4px）
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from ifh.ui.theme import load_tokens, token_value

PROJECT_ROOT = Path(__file__).resolve().parents[3]
ICON_DIR = PROJECT_ROOT / "resources" / "icons"

#: 图标源文件里的占位色，装载时换成令牌色
_CURRENT_COLOR = "currentColor"
_CURRENT_COLOR_RE = re.compile(_CURRENT_COLOR)

#: 默认图标色（跟随所在文字颜色）。语义色徽标可用 icon_color 覆盖。
DEFAULT_COLOR_TOKEN = "color.text.secondary"
PRIMARY_ON_TOKEN = "color.primary.on"

_ICON_CACHE: Dict[Tuple[str, int, str], QIcon] = {}


class IconError(RuntimeError):
    """图标缺失或渲染失败。图标缺失会让按钮变成没有意义的方块，必须显式失败。"""


def icon_dir() -> Path:
    return ICON_DIR


def icon_path(name: str) -> Path:
    """图标资源路径。"""
    return ICON_DIR / f"{name}.svg"


def available_icons() -> List[str]:
    """本机可用的图标名（按文件名排序）。"""
    if not ICON_DIR.is_dir():
        return []
    return sorted(p.stem for p in ICON_DIR.glob("*.svg") if p.is_file())


def resolve_color(token_path: str = DEFAULT_COLOR_TOKEN) -> str:
    """从令牌取一个颜色值。取不到就报错，不静默退回黑色。"""
    value = token_value(load_tokens(), token_path)
    if not value:
        raise IconError(f"令牌里没有颜色：{token_path}")
    return str(value)


def render_pixmap(
    name: str,
    *,
    size: int = 16,
    color: Optional[str] = None,
    color_token: str = DEFAULT_COLOR_TOKEN,
) -> QPixmap:
    """把一个 Lucide SVG 渲染成指定尺寸、指定颜色的位图。

    `color` 显式给色值时优先用它（调用方从令牌取好的）；否则按 `color_token`
    从令牌取。两条路都不落裸色值到代码里。
    """
    path = icon_path(name)
    if not path.is_file():
        raise IconError(f"图标不存在：{path}（可用图标：{available_icons()}）")

    resolved = color or resolve_color(color_token)
    source = _CURRENT_COLOR_RE.sub(resolved, path.read_text(encoding="utf-8"))

    renderer = QSvgRenderer(QByteArray(source.encode("utf-8")))
    if not renderer.isValid():
        raise IconError(f"图标不是合法 SVG：{path}")

    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter, QRectF(0, 0, size, size))
    painter.end()
    return pixmap


def icon(
    name: str,
    *,
    size: int = 16,
    color: Optional[str] = None,
    color_token: str = DEFAULT_COLOR_TOKEN,
) -> QIcon:
    """取一个图标（带缓存）。同名同尺寸同色只渲染一次。"""
    resolved_key = color or f"token:{color_token}"
    key = (name, size, resolved_key)
    cached = _ICON_CACHE.get(key)
    if cached is None:
        cached = QIcon(render_pixmap(name, size=size, color=color, color_token=color_token))
        _ICON_CACHE[key] = cached
    return cached


def clear_cache() -> None:
    """清掉渲染缓存（切配色模式后调用）。"""
    _ICON_CACHE.clear()
