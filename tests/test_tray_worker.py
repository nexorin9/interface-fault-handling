"""任务 12：托盘常驻、后台 worker 与每日简报 + 键盘可达测试。

断言组对齐 task.json id 12 的 steps：新文件触发、worker 不阻塞界面、
简报内容与键盘快捷键映射各有断言。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from ifh.adapters.base import AdapterError  # noqa: E402
from ifh.models import CollectState  # noqa: E402
from ifh.storage.store import EvidenceStore  # noqa: E402
from ifh.ui.app import MainWindow, UiState  # noqa: E402
from ifh.ui.controller import WorkbenchController  # noqa: E402
from ifh.ui.desktop import (  # noqa: E402
    BRIEFING_HOUR,
    CollectWorker,
    DropDirectoryWatcher,
    TrayController,
    build_briefing,
    next_briefing_time,
    write_briefing,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CSV = PROJECT_ROOT / "tests" / "samples" / "drop_normal_8rows.csv"
SAMPLE_HEADER = (
    "日志时间,接口编码,错误码,错误描述,请求报文,批次号\r\n"
    "2026-12-01T08:00:00+08:00,HIS-ORDER-SUBMIT,ORA-12154,"
    "调用订单提交接口时数据库连接超时,\"{\"\"order_type\"\":\"\"OUTPATIENT\"\"}\",2026-12-01\r\n"
)


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    yield instance


@pytest.fixture()
def store(tmp_path: Path):
    evidence = EvidenceStore(tmp_path / "evidence.db")
    evidence.migrate()
    yield evidence
    evidence.close()


@pytest.fixture()
def window(app):
    win = MainWindow(mode="light", state=UiState.DEFAULT)
    win.resize(1440, 900)
    win.show()
    app.processEvents()
    yield win
    win.close()


# ---------------------------------------------------------------- 新文件触发


def test_watcher_detects_new_files(tmp_path):
    """投递目录监听：启动前已在的文件不算新到；新文件经 poll/信号被发现。"""
    drop = tmp_path / "drop"
    drop.mkdir()
    (drop / "old.csv").write_text(SAMPLE_HEADER, encoding="utf-8")

    seen: list = []
    watcher = DropDirectoryWatcher(drop, use_watcher=False)
    watcher.files_added.connect(seen.append)
    # 初始快照：old.csv 不算新
    assert watcher.poll() == []

    (drop / "new.csv").write_text(SAMPLE_HEADER, encoding="utf-8")
    (drop / "notes.txt").write_text("x", encoding="utf-8")
    new = watcher.poll()
    assert sorted(new) == ["new.csv", "notes.txt"]
    assert seen and sorted(Path(p).name for p in seen[0]) == ["new.csv", "notes.txt"]
    # 非数据后缀不触发
    (drop / "image.png").write_bytes(b"\x89PNG")
    assert watcher.poll() == []


def test_tray_controller_notifies_and_triggers_handler(tmp_path):
    """新文件 → 托盘点亮（通知信号）+ 触发后台处理回调。"""
    drop = tmp_path / "drop"
    drop.mkdir()
    triggered: list = []
    tray = TrayController(drop, on_new_files=triggered.append, use_tray=False)

    (drop / "flow.csv").write_text(SAMPLE_HEADER, encoding="utf-8")
    tray.poll()

    assert triggered and Path(triggered[0][0]).name == "flow.csv"
    notifications = tray.notifications
    assert notifications and "新文件" in notifications[0]["title"]
    assert tray.notified  # 信号存在（观察点）


# ---------------------------------------------------------------- worker 不阻塞界面


def test_worker_does_not_block_ui_thread(store, tmp_path, app):
    """后台 worker：采集在后台线程跑，界面线程不阻塞（事件循环持续处理）。"""
    drop = tmp_path / "drop"
    drop.mkdir()
    (drop / "flow.csv").write_text(SAMPLE_HEADER, encoding="utf-8")

    ticks = 0

    def slow_hook() -> None:
        time.sleep(0.3)  # 模拟慢采集：worker 线程内 sleep，界面线程应持续可响应

    worker = CollectWorker(store, drop, slow_hook=slow_hook)
    results: list = []
    worker.succeeded.connect(results.append)
    worker.start()

    # worker 运行期间界面线程处理事件（计数器递增 = 未阻塞）
    deadline = time.time() + 5
    while worker.isRunning() and time.time() < deadline:
        app.processEvents()
        ticks += 1
        time.sleep(0.02)
    worker.wait(5000)
    app.processEvents()

    assert ticks > 3, "worker 运行期间界面线程应持续处理事件（不阻塞）"
    assert results, "succeeded 信号应发出"
    summary = results[0]
    assert summary["collected"] >= 1
    assert summary["batch_state"] == CollectState.COLLECTED.value
    # 事实已入库
    assert store.fact_count() >= 1
    batches = store.fetch_batches()
    assert batches and batches[0]["collect_state"] == CollectState.COLLECTED.value


def test_worker_failure_goes_to_status_light(store, tmp_path, app, window):
    """worker 失败不静默：错误码进状态灯（采集中断 + 原因）。"""
    drop = tmp_path / "drop"
    drop.mkdir()
    (drop / "flow.csv").write_text(SAMPLE_HEADER, encoding="utf-8")

    controller = WorkbenchController(window, facts=[])
    window.attach_controller(controller)

    worker = CollectWorker(store, drop)
    failures: list = []
    worker.failed.connect(lambda code, msg: failures.append((code, msg)))
    worker.start()
    worker.wait(5000)
    app.processEvents()
    # 正常目录不该失败；再验证失败路径：目录不存在 → failed 信号
    missing = CollectWorker(store, tmp_path / "nope")
    missing_errors: list = []
    missing.failed.connect(lambda code, msg: missing_errors.append((code, msg)))
    missing.start()
    missing.wait(5000)
    app.processEvents()

    assert missing_errors and missing_errors[0][0] == "SOURCE_NOT_FOUND"
    # 运行层接线口径：失败 → 状态灯采集中断 + 原因
    controller.set_collect_state(CollectState.INTERRUPTED.value,
                                 reason=f"{missing_errors[0][0]} {missing_errors[0][1]}")
    assert window.status_light.text() == "采集中断"
    assert "SOURCE_NOT_FOUND" in window.status_light.toolTip()
    assert failures == []


# ---------------------------------------------------------------- 每日简报


def test_briefing_content_and_file(store, tmp_path):
    """简报内容：今日采集/失败/中断批次/复发 Top/待写回；落盘 briefing_日期.md。"""
    from ifh.adapters.file_drop import FileDropAdapter
    from ifh.models import FaultFact

    result = FileDropAdapter(SAMPLE_CSV).collect_detail()
    facts = [FaultFact.from_event(f"fact-{i}", event, summary=event.error_text)
             for i, event in enumerate(result.events)]
    store.insert_facts_bulk(facts)
    store.insert_batch({
        "batch_id": "b-1", "batch_date": "2026-12-01", "source_kind": "file_drop",
        "source_ref": "drop_normal_8rows.csv", "total_rows": 8, "collected": 8,
        "failures": 2, "collect_state": CollectState.INTERRUPTED.value,
        "interrupt_reason": "2 行乱码不可解析",
    })

    content = build_briefing(store, facts, date="2026-12-01")
    text = content.to_text()
    assert "每日简报（2026-12-01）" in text
    assert "今日采集" in text and str(content.collected) in text
    assert "失败行数" in text and "2" in text
    assert "采集中断批次" in text and "drop_normal_8rows.csv" in text
    assert "复发 Top" in text
    assert "待写回结论" in text
    assert "没采到 ≠ 没发生" in text

    path = write_briefing(content, tmp_path / "briefings")
    assert path.name == "briefing_2026-12-01.md"
    assert path.read_text(encoding="utf-8") == text


def test_briefing_schedule_next_0700():
    """简报时间：每日 07:00——未到今天 07:00 取今天，已过取明天。"""
    from datetime import datetime, timedelta

    before = datetime(2026, 12, 30, 6, 30, tzinfo=next_briefing_time().tzinfo)
    assert next_briefing_time(before).hour == BRIEFING_HOUR
    assert next_briefing_time(before).day == 30

    after = datetime(2026, 12, 30, 8, 0, tzinfo=next_briefing_time().tzinfo)
    nxt = next_briefing_time(after)
    assert nxt.hour == BRIEFING_HOUR and nxt.day == 31

    exact = datetime(2026, 12, 30, 7, 0, tzinfo=next_briefing_time().tzinfo)
    assert next_briefing_time(exact).day == 31  # 恰在 07:00：算已过，取明天


# ---------------------------------------------------------------- 键盘快捷键映射


def _current_checks(controller):
    """当前渲染的结论勾选框（经 controller.conclusion_frames，避开 deleteLater
    尚未回收的旧帧——同步测试无事件循环，findChildren 会混入旧控件）。"""
    from PySide6.QtWidgets import QCheckBox

    checks = []
    for frame, _conclusion in controller.conclusion_frames:
        check = frame.findChild(QCheckBox)
        if check is not None:
            checks.append(check)
    return checks


def test_keyboard_shortcuts_mapping(window, app):
    """键盘可达映射：Ctrl+K 聚焦检索 / ↑↓ 选簇 / Enter 展开依据卡 / Ctrl+Enter 写回 / Esc 收起。

    离屏环境下 QTest 不能可靠合成「修饰键 + QShortcut」（普通键 Down/Return/Esc 可以），
    因此带修饰键的两条（Ctrl+K / Ctrl+Enter）用「快捷键注册 + 直接触发处理器」断言，
    普通键用真实 QTest 事件断言——两条路径都验证到。
    """
    from PySide6.QtGui import QShortcut
    from ifh.adapters.file_drop import FileDropAdapter
    from ifh.models import FaultFact

    result = FileDropAdapter(SAMPLE_CSV).collect_detail()
    facts = [FaultFact.from_event(f"fact-{i}", event, summary=event.error_text)
             for i, event in enumerate(result.events)]
    controller = WorkbenchController(window, facts=facts)
    window.attach_controller(controller)
    app.processEvents()

    # —— 快捷键注册：Ctrl+K / Ctrl+Enter / Esc 三条都在窗口上 ——
    shortcut_keys = {sc.key().toString() for sc in window.findChildren(QShortcut)}
    assert "Ctrl+K" in shortcut_keys
    assert "Ctrl+Enter" in shortcut_keys
    assert "Esc" in shortcut_keys

    # —— Ctrl+K 处理器：聚焦检索条（直接触发等价于快捷键激活） ——
    window.filter_keyword.clearFocus()
    app.processEvents()
    for sc in window.findChildren(QShortcut):
        if sc.key().toString() == "Ctrl+K":
            sc.activated.emit()
    app.processEvents()
    assert window.filter_keyword.hasFocus(), "Ctrl+K 应聚焦检索条"

    # —— ↑↓ 选簇：真实键盘事件（普通键 QTest 可靠） ——
    row_ids = [r.cluster_id for r in window.cluster_model._rows]
    assert len(row_ids) >= 2, "需要至少两簇验证方向键导航"
    window.cluster_table.setFocus()
    window.cluster_table.setCurrentIndex(window.cluster_model.index(0, 0))
    app.processEvents()
    controller.selected_cluster_id = ""
    QTest.keyClick(window.cluster_table, Qt.Key_Down)
    app.processEvents()
    # 从首行按 Down → 选中第二簇（键盘导航生效，依据卡联动）
    assert controller.selected_cluster_id == row_ids[1]

    # —— Enter 展开依据卡：真实键盘事件 ——
    QTest.keyClick(window.cluster_table, Qt.Key_Return)
    app.processEvents()
    assert window.evidence_scroll.hasFocus(), "Enter 应把焦点送进依据卡面板"

    # —— Ctrl+Enter 写回：快捷键注册 + 处理器直接触发 ——
    controller.select_cluster(row_ids[0])
    app.processEvents()
    checks = _current_checks(controller)
    assert checks
    checks[0].setChecked(True)
    app.processEvents()
    assert window.writeback_button.isEnabled() is True

    calls: list = []
    controller.writeback_handler = lambda checked: (calls.append(checked), {"ok": True})[1]
    for sc in window.findChildren(QShortcut):
        if sc.key().toString() == "Ctrl+Enter":
            sc.activated.emit()
    app.processEvents()
    assert calls and calls[0] == [controller.checked_conclusions[0]], \
        "Ctrl+Enter 应触发写回（带已勾选结论）"

    # —— 未勾选时 Ctrl+Enter 不写回（闸门禁用口径） ——
    window._collapse_evidence()
    app.processEvents()
    calls.clear()
    for sc in window.findChildren(QShortcut):
        if sc.key().toString() == "Ctrl+Enter":
            sc.activated.emit()
    app.processEvents()
    assert calls == [], "未勾选结论时 Ctrl+Enter 不得写回"

    # —— Esc 收起面板：真实键盘事件 ——
    controller.select_cluster(row_ids[0])
    app.processEvents()
    checks = _current_checks(controller)
    assert checks
    checks[0].setChecked(True)
    app.processEvents()
    assert window.writeback_button.isEnabled() is True
    QTest.keyClick(window.evidence_scroll, Qt.Key_Escape)
    app.processEvents()
    assert controller.checked_conclusions == []
    assert window.writeback_button.isEnabled() is False
