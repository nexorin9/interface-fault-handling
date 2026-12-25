"""CJK 字体兜底注册（离屏渲染用）。

离屏 Qt 平台（``QT_QPA_PLATFORM=offscreen``）在本机可能一个字体都找不到
（``QFontDatabase.families()`` 返回空），中文会渲染成豆腐块（方框）。本模块把
Windows / macOS / Linux 的系统 CJK 字体注册进 Qt 字体库，让离屏截图与真实桌面
渲染一致。

真实桌面上 Qt 本就能找到系统字体，``addApplicationFont`` 重复注册同一字体无害
（Qt 内部去重），故 ``run()`` 也可安全调用以兜底精简桌面环境。
"""

from __future__ import annotations

from typing import List

#: 各平台候选 CJK 字体路径（按优先级；存在即注册）。
_CJK_FONT_CANDIDATES: List[str] = [
    # Windows（中文系统标配）
    r"C:\Windows\Fonts\msyh.ttc",        # 微软雅黑
    r"C:\Windows\Fonts\msyhbd.ttc",      # 微软雅黑 Bold
    r"C:\Windows\Fonts\simsun.ttc",      # 宋体
    r"C:\Windows\Fonts\simhei.ttf",      # 黑体
    r"C:\Windows\Fonts\simkai.ttf",      # 楷体
    r"C:\Windows\Fonts\Deng.ttf",        # 等线
    r"C:\Windows\Fonts\NotoSansSC-VF.ttf",  # Noto Sans SC（变量字体）
    # macOS
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    # Linux（fontconfig 常见路径）
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
]


def ensure_cjk_fonts() -> List[str]:
    """注册系统 CJK 字体，返回成功加载的字体族名列表。

    应在 ``QApplication`` 创建后调用（``addApplicationFont`` 需要 GUI 应用实例）。
    重复调用安全（Qt 内部对同一路径去重）。
    """
    import os

    from PySide6.QtGui import QFontDatabase

    loaded: List[str] = []
    for path in _CJK_FONT_CANDIDATES:
        if not os.path.exists(path):
            continue
        try:
            font_id = QFontDatabase.addApplicationFont(path)
        except Exception:  # pragma: no cover - 字体文件损坏等兜底
            continue
        if font_id >= 0:
            loaded.extend(QFontDatabase.applicationFontFamilies(font_id))
    return loaded


def has_cjk_glyph(family: str, text: str) -> bool:
    """核对某字体族是否真含这些字符的字形（豆腐块判定的程序化兜底）。

    ``QFontDatabase.hasGlyph`` 在部分 PySide6 版本不可用时退化为「字体族已注册」
    判断（注册成功即该字体文件含完整 CJK 字形集）。
    """
    from PySide6.QtGui import QFontDatabase

    try:
        return all(QFontDatabase.hasGlyph(family, ch) for ch in text if ch.strip())
    except (AttributeError, TypeError):  # pragma: no cover - 旧版 PySide6 无 hasGlyph
        return family in QFontDatabase.families()