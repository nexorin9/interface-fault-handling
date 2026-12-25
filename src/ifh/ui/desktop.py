"""桌面常驻层（任务 12）：托盘图标、后台采集 worker、投递目录监听与每日简报。

- **托盘常驻**：``QSystemTrayIcon``（平台不可用时降级为无图标运行，逻辑不变）；
  投递目录有新文件 → 托盘点亮（气泡通知）并触发后台处理；
- **后台 worker**：采集/抽取在 ``QThread`` 后台线程跑，界面线程不阻塞；
  失败不静默——错误码进状态灯（``failed`` 信号由运行层接 ``set_collect_state``）；
- **每日简报**：每天 07:00 生成当日简报（写文件 + 托盘通知）；内容含
  今日采集条数 / 失败行数 / 中断批次 / 复发 Top / 待写回条数；
- **键盘可达**：Ctrl+K 聚焦检索、↑↓ 选簇、Enter 展开依据卡、Ctrl+Enter 写回、
  Esc 收起（快捷键本体在 ``app.attach_controller``，这里只补 Enter 展开的接线）。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from PySide6.QtCore import QObject, QThread, Signal, Slot

from ifh.adapters.file_drop import read_drop_dir
from ifh.models import CollectState, FaultFact
from ifh.storage.store import EvidenceStore

_CST = timezone(timedelta(hours=8))

#: 每日简报时间（07:00，院前交班前生成）。
BRIEFING_HOUR = 7


def _now() -> datetime:
    return datetime.now(_CST)


# ============================================================ 后台采集 worker


class CollectWorker(QThread):
    """后台采集线程：读投递目录 → 事实入库 → 批次登记。

    界面线程 ``start()`` 后立即返回；完成发 ``succeeded(summary)``、
    失败发 ``failed(error_code, message)``——失败进状态灯，不静默。
    """

    succeeded = Signal(dict)
    failed = Signal(str, str)

    def __init__(
        self,
        store: EvidenceStore,
        drop_dir: Path,
        *,
        ingest_time: Optional[str] = None,
        slow_hook: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__()
        self.store = store
        self.drop_dir = Path(drop_dir)
        self.ingest_time = ingest_time
        self.slow_hook = slow_hook  # 测试用：模拟慢采集，验证界面线程不阻塞

    def run(self) -> None:  # noqa: D102（QThread 契约）
        try:
            if self.slow_hook is not None:
                self.slow_hook()
            results = read_drop_dir(self.drop_dir, ingest_time=self.ingest_time)
        except Exception as exc:  # AdapterError 与其它异常都进失败信号
            error_code = getattr(exc, "error_code", None) or "COLLECT_FAILED"
            self.failed.emit(str(error_code), str(exc))
            return

        total_rows = collected = failures = duplicates = skipped = 0
        facts: List[FaultFact] = []
        batch_date = (self.ingest_time or _now().isoformat())[:10]
        for index, read in enumerate(results):
            total_rows += getattr(read, "total_rows", len(read.events)) or len(read.events)
            collected += len(read.events)
            failures += len(read.failures)
            duplicates += getattr(read, "duplicate_rows", 0) or 0
            skipped += getattr(read, "skipped_rows", 0) or 0
            for event_index, event in enumerate(read.events):
                fact_id = "fact-drop-" + hashlib.sha256(
                    f"{read.source_ref}|{event_index}|{event.event_time}".encode("utf-8"),
                ).hexdigest()[:12]
                facts.append(FaultFact.from_event(fact_id, event, summary=event.error_text))

        if facts:
            self.store.insert_facts_bulk(facts)

        # 批次登记：有失败行 → 采集中断（含原因），全成 → 已采到
        batch_state = (
            CollectState.COLLECTED.value if failures == 0 else CollectState.INTERRUPTED.value
        )
        self.store.insert_batch({
            "batch_id": f"batch-{batch_date}-{index + 1:03d}",
            "batch_date": batch_date,
            "source_kind": "file_drop",
            "source_ref": self.drop_dir.name,
            "total_rows": total_rows,
            "collected": collected,
            "failures": failures,
            "duplicate_rows": duplicates,
            "skipped_rows": skipped,
            "collect_state": batch_state,
            "interrupt_reason": "" if failures == 0 else f"{failures} 行解析失败（坏文件不拖垮整批）",
            "started_at": self.ingest_time or _now().isoformat(),
        })
        self.succeeded.emit({
            "files": len(results),
            "collected": collected,
            "failures": failures,
            "batch_state": batch_state,
            "fact_ids": [f.fact_id for f in facts],
        })


# ============================================================ 投递目录监听


class DropDirectoryWatcher(QObject):
    """投递目录监听：QFileSystemWatcher 实时 + ``poll()`` 手动扫描兜底。

    新文件（.csv/.xlsx/.txt/.log）→ ``files_added(paths)`` 信号；
    监听不可用的平台（或离屏测试）用 ``poll()`` 对比上次快照仍能发现新文件。
    """

    files_added = Signal(list)

    _SUFFIXES = (".csv", ".xlsx", ".txt", ".log")

    def __init__(self, drop_dir: Path, *, use_watcher: bool = True) -> None:
        super().__init__()
        self.drop_dir = Path(drop_dir)
        self._known: set = set()
        self._watcher = None
        if use_watcher:
            try:
                from PySide6.QtCore import QFileSystemWatcher

                self._watcher = QFileSystemWatcher()
                if self.drop_dir.is_dir():
                    self._watcher.addPath(str(self.drop_dir))
                    self._watcher.directoryChanged.connect(self._on_directory_changed)
            except Exception:  # pragma: no cover - 平台不支持监听时降级为轮询
                self._watcher = None
        self.poll()  # 初始快照：启动前已在的文件不算「新到」

    def _current_files(self) -> set:
        if not self.drop_dir.is_dir():
            return set()
        return {
            p.name for p in self.drop_dir.iterdir()
            if p.suffix.lower() in self._SUFFIXES and p.is_file()
        }

    def poll(self) -> List[str]:
        """手动扫描：返回相对上次快照新到的文件名（并更新快照）。"""
        current = self._current_files()
        new = sorted(current - self._known)
        self._known = current
        if new:
            self.files_added.emit([str(self.drop_dir / name) for name in new])
        return new

    def _on_directory_changed(self, _path: str) -> None:
        self.poll()

    @property
    def watching(self) -> bool:
        return self._watcher is not None and bool(self._watcher.watchedPaths())


# ============================================================ 托盘控制


class TrayController(QObject):
    """托盘常驻：新文件点亮托盘（气泡）并触发后台处理；简报通知复用同一通道。"""

    notified = Signal(str, str)  # (title, message)——测试与运行层的观察点

    def __init__(
        self,
        drop_dir: Path,
        *,
        on_new_files: Optional[Callable[[List[str]], None]] = None,
        use_tray: bool = True,
    ) -> None:
        super().__init__()
        self.on_new_files = on_new_files
        self._tray = None
        if use_tray:
            try:
                from PySide6.QtWidgets import QSystemTrayIcon

                if QSystemTrayIcon.isSystemTrayAvailable():
                    self._tray = QSystemTrayIcon()
                    self._tray.setToolTip("接口故障处置系统 · 常驻监听投递目录")
                    self._tray.show()
            except Exception:  # pragma: no cover - 无托盘平台降级
                self._tray = None
        self.watcher = DropDirectoryWatcher(drop_dir)
        self.watcher.files_added.connect(self._on_files_added)
        self._notify_queue: List[Dict[str, str]] = []

    def _on_files_added(self, paths: List[str]) -> None:
        # 点亮托盘（气泡通知）+ 触发后台处理
        self.notify("投递目录有新文件", f"发现 {len(paths)} 个新文件，开始后台采集")
        if self.on_new_files is not None:
            self.on_new_files(paths)

    def notify(self, title: str, message: str) -> None:
        """托盘通知：真托盘 showMessage；不可用时进通知队列（测试可复核）。"""
        self._notify_queue.append({"title": title, "message": message})
        if self._tray is not None:
            try:
                self._tray.showMessage(title, message)
            except Exception:  # pragma: no cover
                pass
        self.notified.emit(title, message)

    @property
    def notifications(self) -> List[Dict[str, str]]:
        return list(self._notify_queue)

    def poll(self) -> List[str]:
        return self.watcher.poll()


# ============================================================ 每日简报


@dataclass
class BriefingContent:
    """简报内容：今日采集 / 失败 / 中断批次 / 复发 Top / 待写回。"""

    date: str
    collected: int = 0
    failures: int = 0
    interrupted_batches: List[str] = field(default_factory=list)
    top_recurring: List[Dict[str, Any]] = field(default_factory=list)
    pending_writeback: int = 0

    def to_text(self) -> str:
        lines = [
            f"# 接口故障处置 · 每日简报（{self.date}）",
            "",
            f"- 今日采集：{self.collected} 条事实",
            f"- 失败行数：{self.failures}"
            + ("（坏文件不拖垮整批，已入失败清单）" if self.failures else ""),
            f"- 采集中断批次：{len(self.interrupted_batches)} 个"
            + ("：" + "；".join(self.interrupted_batches) if self.interrupted_batches else "（无）"),
            "- 复发 Top：",
        ]
        if self.top_recurring:
            for entry in self.top_recurring:
                lines.append(
                    f"  - {entry['interface_code']} {entry['normalized_error_code']}"
                    f"：{entry['recurrence_count']} 次"
                )
        else:
            lines.append("  - （暂无复发簇）")
        lines.append(f"- 待写回结论：{self.pending_writeback} 条（需人工逐条勾选后写回 ITSM）")
        lines.append("")
        lines.append("> 没采到 ≠ 没发生：中断/未采集批次的文案不写成「无故障」。")
        return "\n".join(lines)


def build_briefing(store: EvidenceStore, facts: Sequence[FaultFact], *,
                   date: Optional[str] = None) -> BriefingContent:
    """从证据库与事实语料组装当日简报。"""
    day = date or _now().strftime("%Y-%m-%d")
    content = BriefingContent(date=day)

    batches = store.fetch_batches()
    content.collected = sum(b["collected"] for b in batches)
    content.failures = sum(b["failures"] for b in batches)
    content.interrupted_batches = [
        f"{b['batch_date']}·{b['source_ref']}" for b in batches
        if b["collect_state"] == CollectState.INTERRUPTED.value
    ]

    # 复发 Top（按归簇键聚合计数，取前 5）
    grouped: Dict[str, int] = {}
    for fact in facts:
        key = f"{fact.interface_code}|{fact.normalized_error_code}"
        grouped[key] = grouped.get(key, 0) + 1
    top = sorted(grouped.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    content.top_recurring = [
        {"interface_code": key.split("|", 1)[0],
         "normalized_error_code": key.split("|", 1)[1],
         "recurrence_count": count}
        for key, count in top
    ]

    # 待写回：状态为「待确认」的事实条数
    content.pending_writeback = sum(
        1 for fact in facts if fact.state == "待确认"
    )
    return content


def write_briefing(content: BriefingContent, out_dir: Path) -> Path:
    """简报落盘：``briefing_YYYY-MM-DD.md``（文件 + 托盘通知由运行层接）。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"briefing_{content.date}.md"
    path.write_text(content.to_text(), encoding="utf-8")
    return path


def next_briefing_time(now: Optional[datetime] = None) -> datetime:
    """下一次简报时间：今天 07:00（未到）或明天 07:00（已过）。"""
    moment = now or _now()
    today_seven = moment.replace(hour=BRIEFING_HOUR, minute=0, second=0, microsecond=0)
    if moment < today_seven:
        return today_seven
    return today_seven + timedelta(days=1)