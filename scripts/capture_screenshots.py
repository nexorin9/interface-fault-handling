"""任务 14：采集真实运行截图到 docs/screenshots/。

截图必须在目标环境**真跑**出来（CLI 与桌面主窗口），禁止用设计稿或概念图冒充实测。
跑本脚本前金标准回归须全绿（``scripts/run_gold_matrix.py`` → reports/gold-matrix.json
``thresholds_passed=true``），否则截的是没跑通的界面。

产出：

- ``01-main.png``        主屏满数据（三栏 + 真实检索簇 + 依据卡，离屏真实 Qt 渲染）
- ``02-empty.png``       空态（给下一步动作）
- ``03-error.png``       错态（错误码 + 重试入口）
- ``04-loading.png``     加载态（骨架屏）
- ``05-terminal-session.txt``  终端会话真跑捕获（collect→search→run-summary 的 stdout）
- ``06-export-report.txt``     导出报告片段（out/evidence_cards.json 渲染的终端输出）
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(PROJECT_ROOT / "src"))

SHOT_DIR = PROJECT_ROOT / "docs" / "screenshots"
SAMPLE_CSV = PROJECT_ROOT / "tests" / "samples" / "drop_normal_8rows.csv"
OUT_DIR = PROJECT_ROOT / "out" / "capture"


def _render_state(state, filename: str, *, with_data: bool = False) -> None:
    """离屏渲染主窗口某态并截图。with_data=True 时接真实检索数据（满数据主屏）。"""
    from PySide6.QtWidgets import QApplication

    from ifh.adapters.file_drop import FileDropAdapter
    from ifh.models import FaultFact
    from ifh.ui.app import MainWindow, UiState
    from ifh.ui.controller import WorkbenchController

    app = QApplication.instance() or QApplication([])
    _ensure_app_fonts()  # 字体注册须在 QApplication 创建后
    win = MainWindow(mode="light", state=UiState.DEFAULT)
    win.resize(1440, 900)
    win.show()
    app.processEvents()

    if with_data:
        result = FileDropAdapter(SAMPLE_CSV).collect_detail()
        facts = [FaultFact.from_event(f"fact-{i}", event, summary=event.error_text)
                 for i, event in enumerate(result.events)]
        controller = WorkbenchController(win, facts=facts)
        win.attach_controller(controller)
        app.processEvents()
        # 选中复发最高的簇，右栏出依据卡（满数据主屏）
        if win.cluster_model.rowCount():
            controller.select_cluster(win.cluster_model._rows[0].cluster_id)
            app.processEvents()

    win.set_ui_state(state)
    app.processEvents()
    app.processEvents()

    path = SHOT_DIR / f"{filename}.png"
    pixmap = win.grab()
    pixmap.save(str(path))
    win.close()
    print(f"  截图 {path.name}（{path.stat().st_size} B）")


def _ensure_app_fonts() -> None:
    """注册系统 CJK 字体并设应用字体（离屏渲染兜底）。

    离屏 Qt 平台可能找不到任何字体（families()==0）→ 中文渲染成豆腐块。
    先注册 Windows/macOS/Linux 系统 CJK 字体，再把应用字体设为令牌栈解析出的
    首个可用 CJK 族（本机为 Microsoft YaHei），截图即为真实字形。
    """
    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import QApplication

    from ifh.ui.fonts import ensure_cjk_fonts, has_cjk_glyph
    from ifh.ui.theme import load_tokens, resolve_font_family, token_value

    ensure_cjk_fonts()
    ns = load_tokens("light")
    stack = token_value(ns, "font.family.sans") or ["sans-serif"]
    family = resolve_font_family(stack)
    # 兜底核对：解析出的字体族须真含中文 glyphs，否则退回第一个已注册 CJK 族
    if not has_cjk_glyph(family, "接口故障处置系统"):
        from PySide6.QtGui import QFontDatabase
        cjk = [f for f in QFontDatabase.families()
               if has_cjk_glyph(f, "接口故障处置系统")]
        family = cjk[0] if cjk else family
    app = QApplication.instance()
    if app is not None:
        app.setFont(QFont(family, 13))


def _capture_terminal_session() -> None:
    """终端会话真跑捕获：collect → search → run-summary 的 stdout 落盘。"""
    env = dict(os.environ, PYTHONPATH=str(PROJECT_ROOT / "src"), PYTHONIOENCODING="utf-8")
    commands = [
        [sys.executable, "-X", "utf8", "-m", "ifh.cli", "collect",
         "--source", str(SAMPLE_CSV), "--out", str(OUT_DIR)],
        [sys.executable, "-X", "utf8", "-m", "ifh.cli", "search",
         "--facts", str(OUT_DIR / "fault_facts.jsonl"), "--out", str(OUT_DIR),
         "--keyword", "连接超时", "--top-k", "3"],
        [sys.executable, "-X", "utf8", "-m", "ifh.cli", "run-summary",
         "--source", str(SAMPLE_CSV), "--out", str(OUT_DIR)],
    ]
    lines = ["$ 接口故障处置系统 · 终端会话真跑捕获（collect → search → run-summary）", "=" * 72]
    for cmd in commands:
        # cmd = [python, -X, utf8, -m, ifh.cli, <子命令>, ...] → 取子命令起的部分
        pretty = "python -m ifh.cli " + " ".join(cmd[5:])
        lines.append("")
        lines.append(f"$ {pretty}")
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              cwd=str(PROJECT_ROOT), env=env)
        lines.append(proc.stdout.rstrip())
        if proc.stderr.strip():
            lines.append(f"[stderr] {proc.stderr.rstrip()[:400]}")
        lines.append(f"[exit code: {proc.returncode}]")
    lines.append("")
    lines.append("=" * 72)
    lines.append("说明：以上为真实命令输出（脱敏样例数据），非设计稿。命中先例为 0 或 N 取决于")
    lines.append("样例语料；search 无先例时显示「首次出现 · 无先例」（R2 拒判，不套旧结论）。")
    (SHOT_DIR / "05-terminal-session.txt").write_text("\n".join(lines), encoding="utf-8")
    print(f"  终端会话 {len(lines)} 行 → 05-terminal-session.txt")


def _capture_export_report() -> None:
    """导出报告片段：out/evidence_cards.json 渲染的终端输出落盘。

    先跑一次带关键词的 search 生成依据卡（run-summary 的无关键词 search 会
    把 evidence_cards.json 覆盖成 0 卡），确保片段里有真实依据卡可渲染。
    """
    env = dict(os.environ, PYTHONPATH=str(PROJECT_ROOT / "src"), PYTHONIOENCODING="utf-8")
    subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "ifh.cli", "search",
         "--facts", str(OUT_DIR / "fault_facts.jsonl"), "--out", str(OUT_DIR),
         "--keyword", "连接超时", "--top-k", "5"],
        capture_output=True, text=True, encoding="utf-8", cwd=str(PROJECT_ROOT), env=env,
    )
    cards_path = OUT_DIR / "evidence_cards.json"
    lines = ["$ 处置依据卡导出（evidence_cards.json）· 真实运行产物", "=" * 72]
    if cards_path.exists():
        cards = json.loads(cards_path.read_text(encoding="utf-8"))
        # 渲染成终端友好的依据卡台账片段
        if isinstance(cards, dict):
            cards = cards.get("cards", cards.get("data", []))
        for i, card in enumerate(cards[:8], start=1):
            if isinstance(card, dict):
                summary = card.get("summary") or card.get("card_summary") or ""
                iface = card.get("interface_code", "")
                code = card.get("normalized_error_code", "")
                concl = card.get("conclusions", [])
                lines.append(f"[卡 {i}] {iface} {code} · {summary}")
                for c in (concl[:2] if isinstance(concl, list) else []):
                    if isinstance(c, dict):
                        lines.append(f"    - {c.get('conclusion', '')[:60]}"
                                     f"（出处 {c.get('source_ref', '')} 第 {c.get('source_line', '?')} 行）")
            else:
                lines.append(str(card)[:120])
        lines.append(f"… 共 {len(cards)} 张依据卡（完整见 out/capture/evidence_cards.json）")
    else:
        lines.append("（evidence_cards.json 未生成：先跑 collect + search）")
    lines.append("=" * 72)
    lines.append("说明：依据卡每条结论带出处行号（R1 可回指原始记录），内容已脱敏。")
    (SHOT_DIR / "06-export-report.txt").write_text("\n".join(lines), encoding="utf-8")
    print(f"  导出报告片段 → 06-export-report.txt（依据卡 {cards_path.exists()}）")


def main() -> int:
    from ifh.ui.app import UiState

    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    # 金标准回归门槛核对（截图前置条件）
    gold = PROJECT_ROOT / "reports" / "gold-matrix.json"
    if gold.exists():
        data = json.loads(gold.read_text(encoding="utf-8"))
        if not data.get("thresholds_passed"):
            print("金标准回归未达门槛，拒绝截图（截的是没跑通的界面）")
            return 1
        print(f"金标准回归全绿：precision={data['metrics']['precision']} "
              f"recall={data['metrics']['recall']} "
              f"negative_misattachment={data['metrics']['negative_misattachment_rate']}")
    else:
        print("警告：未找到 reports/gold-matrix.json，仍继续截图（建议先跑 run_gold_matrix.py）")

    print("渲染主窗口四态（离屏真实 Qt）：")
    _render_state(UiState.DEFAULT, "01-main", with_data=True)   # 满数据主屏
    _render_state(UiState.EMPTY, "02-empty")                    # 空态
    _render_state(UiState.ERROR, "03-error")                    # 错态
    _render_state(UiState.LOADING, "04-loading")                # 加载态

    print("捕获终端会话真跑：")
    _capture_terminal_session()
    print("捕获导出报告片段：")
    _capture_export_report()

    print(f"完成：docs/screenshots/ 共 {len(list(SHOT_DIR.glob('0*')))} 张运行截图/捕获")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
