"""文件投递取数：网关与 ESB 把当日错误流水落到投递目录。

现场真实情况（ESB / 网关导出）：

- 编码在 UTF-8 BOM、UTF-8、GB18030 之间摇摆；
- 换行在 CRLF / LF 之间摇摆；
- 表头列名有中文列名、英文列名、别名列名三种写法；
- 有的行缺错误码、有的行缺整列、有的行是半截乱码；
- 同一批流水可能重复落盘。

处理口径（对齐 spec.md §2.1 与 §6.3）：

- 缺列 **显式报错**，不静默补默认值；
- 乱码行标「不可解析」并计入失败计数，**不丢弃**；
- 重复行按 `payload_digest` 去重，不全量入库；
- 每条事件都带 `source_ref` + `source_line`（物理行号，表头占第 1 行）。

任务 4 起本模块实现 adapter 统一契约（`base.SourceAdapter`）：CSV 与 xlsx 两种读法、
多表头行跳过、合并单元格展开、半截文件显式报错。数据库视图 / 正式接口 / 人工补录
三条形态见同目录其它 adapter。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from ifh.adapters.base import (
    AdapterError,
    CollectResult,
    SourceAdapter,
    failure_for,
)
from ifh.engine.normalize import (
    degraded_digest,
    normalize_error_code,
    payload_digest,
    payload_shape,
)
from ifh.models import CollectFailure, FaultEvent, ParseStatus

# AdapterError 的真源在 base.py；此处保留导出，旧调用方（cli.py 等）不受影响。
__all__ = [
    "AdapterError",
    "DropReadResult",
    "FileDropAdapter",
    "read_drop_dir",
    "read_drop_file",
]

#: 必填列：缺任一列直接报错（不静默补默认值）。
REQUIRED_COLUMNS: Tuple[str, ...] = ("event_time", "interface_code", "error_text")

#: 列名别名表：现场三种写法（中文 / 英文 / 简称）都能对上。
COLUMN_ALIASES: Dict[str, Tuple[str, ...]] = {
    "event_time": ("日志时间", "事件时间", "发生时间", "错误时间", "event_time", "error_time", "occured_at"),
    "ingest_time": ("采集时间", "入库时间", "入库时刻", "ingest_time", "collected_at"),
    "interface_code": ("接口编码", "接口码", "接口代码", "接口编号", "interface_code", "interface"),
    "caller_system": ("调用方系统", "调用系统", "来源系统", "调用方", "caller_system", "caller"),
    "raw_error_code": ("错误码", "错误代码", "返回码", "厂商错误码", "error_code", "err_code"),
    "error_text": ("错误描述", "错误信息", "错误文案", "异常信息", "异常描述", "error_text", "error_msg"),
    "payload": ("请求报文", "报文", "请求体", "接口报文", "payload", "request_body"),
    "batch_no": ("批次号", "批次", "流水批次", "batch_no", "batch_id"),
    "source_system": ("数据来源", "来源应用", "日志来源", "source_system"),
}

_ENCODINGS: Tuple[str, ...] = ("utf-8", "gb18030")
_CST = timezone(timedelta(hours=8))


@dataclass
class DropReadResult:
    """一次投递目录读取的结果。"""

    source_ref: str
    events: List[FaultEvent] = field(default_factory=list)
    failures: List[CollectFailure] = field(default_factory=list)
    total_rows: int = 0
    duplicate_rows: int = 0
    skipped_rows: int = 0

    @property
    def failure_count(self) -> int:
        return len(self.failures)


def _decode(raw: bytes) -> Tuple[str, Optional[str]]:
    """按 UTF-8 → GB18030 兜底解码；两路都失败返回不可解析。"""
    for encoding in _ENCODINGS:
        try:
            return raw.decode(encoding), None
        except UnicodeDecodeError:
            continue
    return "", "既非 UTF-8 也非 GB18030"


def _strip_bom(text: str) -> str:
    return text[1:] if text.startswith("﻿") else text


def _split_physical_lines(raw: bytes) -> List[bytes]:
    """按物理行切分，保留 CRLF/LF 差异的可见性。

    不整文件解码 —— 整文件解码遇到一行坏字节就会把整批流水打废，
    现场要的恰恰是「一行坏了其余照收」。
    """
    normalized = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return normalized.split(b"\n")


def _quotes_balanced(text: str) -> bool:
    return text.count('"') % 2 == 0


def _merge_continued(lines: Sequence[bytes]) -> List[Tuple[int, bytes]]:
    """把被引号截断的续行接回上一行，并记住物理行号。

    ESB 导出的长错误文案里带换行是常事，CSV 引号不闭合就是被换行截断。
    """
    merged: List[Tuple[int, bytes]] = []
    pending: Optional[Tuple[int, bytes]] = None
    for lineno, raw_line in enumerate(lines, start=1):
        if pending is not None:
            start_no, head = pending
            raw_line = head + b"\n" + raw_line
            pending = None
        text, _ = _decode(raw_line)
        if not _quotes_balanced(text):
            pending = (lineno, raw_line)
            continue
        merged.append((lineno, raw_line))
    if pending is not None:
        # 文件在半截引号处结束：整行标不可解析，但行号要留住
        merged.append(pending)
    return merged


def _map_header(header: Sequence[str]) -> Dict[str, int]:
    """表头 → 规范列名 → 列序。同一规范列只认第一个出现的表头。"""
    mapping: Dict[str, int] = {}
    for idx, cell in enumerate(header):
        name = (cell or "").strip().lstrip("﻿")
        if not name:
            continue
        for canonical, aliases in COLUMN_ALIASES.items():
            if canonical in mapping:
                continue
            if name in aliases:
                mapping[canonical] = idx
                break
    return mapping


def _parse_time(value: str, fallback: str) -> str:
    """事件时间归一到带时区的 ISO8601。解析不了就用采集时间兜底并保持可核对。"""
    text = (value or "").strip()
    if not text:
        return fallback
    normalized = text.replace("/", "-").replace(" ", "T", 1) if " " in text else text
    for candidate in (normalized, normalized.replace("Z", "+00:00")):
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_CST)
        return parsed.isoformat()
    return fallback


def _batch_date_from(path: Path, event_time: str) -> str:
    """批次日期：优先取文件名里的日期，其次取首条事件时间。"""
    stem = path.stem
    for token in stem.replace("_", "-").split("-"):
        if len(token) == 8 and token.isdigit():
            return f"{token[0:4]}-{token[4:6]}-{token[6:8]}"
    return event_time[:10] if event_time else ""


def read_drop_file(path: str | Path, *, ingest_time: Optional[str] = None) -> DropReadResult:
    """读取投递目录里的一份错误流水，产出统一的 `FaultEvent` 列表。

    失败口径：表头缺必填列 → 抛 `AdapterError`（硬失败，不静默补默认值）；
    单行脏 → 进 `failures` 并计入失败计数（不丢行）。
    """
    file_path = Path(path)
    if not file_path.exists():
        raise AdapterError("SOURCE_NOT_FOUND", f"投递文件不存在：{file_path}")
    if file_path.suffix.lower() == ".xlsx":
        return _read_xlsx(file_path, ingest_time=ingest_time)
    return _read_csv(file_path, ingest_time=ingest_time)


def _read_csv(file_path: Path, *, ingest_time: Optional[str] = None) -> DropReadResult:
    """CSV / 文本流水读法（任务 1 竖切已落地的口径原样保留）。"""

    raw = file_path.read_bytes()
    source_ref = file_path.name
    result = DropReadResult(source_ref=source_ref)

    physical = _split_physical_lines(raw)
    merged = _merge_continued(physical)
    if not merged:
        raise AdapterError("SOURCE_EMPTY", f"投递文件为空：{file_path}")

    header_line_no, header_bytes = merged[0]
    header_text, decode_error = _decode(header_bytes)
    if decode_error:
        raise AdapterError("HEADER_UNPARSEABLE", f"表头无法解析：{decode_error}")
    header_text = _strip_bom(header_text)
    header_cells = next(csv.reader(io.StringIO(header_text)))
    column_map = _map_header(header_cells)
    missing = [c for c in REQUIRED_COLUMNS if c not in column_map]
    if missing:
        raise AdapterError(
            "COLUMN_MISSING",
            f"表头缺少必填列：{'、'.join(missing)}（实际表头：{'、'.join(header_cells)}）",
        )

    ingest_ts = ingest_time or datetime.now(_CST).isoformat()
    seen_digests: Dict[Tuple[str, str], int] = {}

    for line_no, line_bytes in merged[1:]:
        if not line_bytes.strip():
            continue
        result.total_rows += 1
        text, decode_error = _decode(line_bytes)
        if decode_error:
            result.failures.append(
                CollectFailure(
                    error_code="ROW_UNDECODABLE",
                    message=f"该行编码无法识别（{decode_error}），标为不可解析",
                    source_ref=source_ref,
                    source_line=line_no,
                    parse_status=ParseStatus.UNPARSEABLE.value,
                    preview=line_bytes[:120].decode("utf-8", errors="replace"),
                )
            )
            continue

        cells = next(csv.reader(io.StringIO(text)))
        if _is_header_row(cells, column_map):
            # 多表头：导出工具重复落表头，跳过并计数，不当脏行报废
            result.skipped_rows += 1
            continue
        if len(cells) < len(header_cells):
            result.failures.append(
                CollectFailure(
                    error_code="ROW_FIELD_MISSING",
                    message=f"该行只有 {len(cells)} 列，表头 {len(header_cells)} 列，缺列不补默认值",
                    source_ref=source_ref,
                    source_line=line_no,
                    parse_status=ParseStatus.UNPARSEABLE.value,
                    preview=" | ".join(cells)[:160],
                )
            )
            continue

        def cell(canonical: str) -> str:
            idx = column_map.get(canonical)
            if idx is None or idx >= len(cells):
                return ""
            return (cells[idx] or "").strip()

        interface_code = cell("interface_code")
        error_text = cell("error_text")
        if not interface_code or not error_text:
            result.failures.append(
                CollectFailure(
                    error_code="ROW_REQUIRED_EMPTY",
                    message="接口编码或错误描述为空，该行不可用",
                    source_ref=source_ref,
                    source_line=line_no,
                    parse_status=ParseStatus.UNPARSEABLE.value,
                    preview=" | ".join(cells)[:160],
                )
            )
            continue

        raw_code = cell("raw_error_code")
        normalized = normalize_error_code(raw_code, error_text)

        payload = cell("payload")
        digest = payload_digest(payload)
        if not digest:
            # 报文缺失：摘要退化为「接口码 + 错误码 + 错误文案」，口径必须稳定
            digest = degraded_digest(interface_code, raw_code, error_text)
            shape = ""
        else:
            shape = payload_shape(payload)

        event_time = _parse_time(cell("event_time"), ingest_ts)

        # 去重口径：同一份报文在**同一时刻**重复投递才算重复落盘；
        # 同一份报文在不同时间再次出现属于复发，必须各留一条（复发检测靠它）。
        dedup_key = (digest, event_time)
        if dedup_key in seen_digests:
            result.duplicate_rows += 1
            continue
        seen_digests[dedup_key] = line_no

        result.events.append(
            FaultEvent(
                event_time=event_time,
                ingest_time=_parse_time(cell("ingest_time"), ingest_ts),
                interface_code=interface_code,
                caller_system=cell("caller_system"),
                raw_error_code=raw_code,
                normalized_error_code=normalized.normalized_error_code,
                error_text=error_text,
                payload_digest=digest,
                payload_shape=shape,
                source_ref=source_ref,
                source_line=line_no,
                batch_date=_batch_date_from(file_path, event_time),
                source_kind="file_drop",
                parse_status=ParseStatus.OK.value,
                normalize_status=normalized.status,
            )
        )

    return result


def _is_header_row(cells: Sequence[str], column_map: Dict[str, int]) -> bool:
    """多表头检测：一行里出现 ≥2 个表头别名 → 判定为重复表头行，跳过不入库。

    现场常见「导出工具每隔 N 行重复一次表头」或「多段拼接导出」；
    重复表头不是数据，也不能当脏行报废整批。
    """
    if not column_map:
        return False
    alias_set = {alias for aliases in COLUMN_ALIASES.values() for alias in aliases}
    hits = sum(1 for cell in cells if (cell or "").strip().lstrip("\ufeff") in alias_set)
    return hits >= 2


def _read_xlsx(file_path: Path, *, ingest_time: Optional[str] = None) -> DropReadResult:
    """xlsx 读法：厂商交付与部分 ESB 导出走 Excel。

    - 合并单元格：按「取消合并并填充」展开（值取左上格），避免必填列出现空洞；
    - 多表头：数据区里重复出现的表头行跳过并计数；
    - 半截文件：openpyxl 打不开（非 zip / 截断）→ `FILE_TRUNCATED` 显式报错；
    - 行号口径与 CSV 一致：首行为表头占第 1 行，数据行从第 2 行起。
    """
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover - 依赖缺失是部署问题
        raise AdapterError("DEPENDENCY_MISSING", f"读取 xlsx 需要 openpyxl：{exc}") from exc

    source_ref = file_path.name
    result = DropReadResult(source_ref=source_ref)
    ingest_ts = ingest_time or datetime.now(_CST).isoformat()

    try:
        # 普通模式加载：read_only 模式拿不到 merged_cells 区域，
        # 而投递目录的 xlsx 是当日错误流水（千行级），内存不是瓶颈。
        workbook = openpyxl.load_workbook(file_path, data_only=True)
    except Exception as exc:  # zipfile.BadZipFile / InvalidFileException 等
        raise AdapterError(
            "FILE_TRUNCATED", f"xlsx 文件无法打开（可能半截或损坏）：{exc}",
        ) from exc

    try:
        sheet = workbook.worksheets[0] if workbook.worksheets else None
        if sheet is None:
            raise AdapterError("SOURCE_EMPTY", f"xlsx 没有工作表：{file_path}")
        rows = _expand_merged_rows(sheet)
    finally:
        workbook.close()

    if not rows:
        raise AdapterError("SOURCE_EMPTY", f"投递文件为空：{file_path}")

    header_cells = [str(c).strip() if c is not None else "" for c in rows[0]]
    column_map = _map_header(header_cells)
    missing = [c for c in REQUIRED_COLUMNS if c not in column_map]
    if missing:
        raise AdapterError(
            "COLUMN_MISSING",
            f"表头缺少必填列：{'、'.join(missing)}（实际表头：{'、'.join(header_cells)}）",
        )

    seen_digests: Dict[Tuple[str, str], int] = {}
    for line_no, cells in enumerate(rows[1:], start=2):
        text_cells = [str(c).strip() if c is not None else "" for c in cells]
        if not any(text_cells):
            continue
        result.total_rows += 1
        if _is_header_row(text_cells, column_map):
            result.skipped_rows += 1
            continue
        if len(text_cells) < len(header_cells):
            result.failures.append(
                failure_for(
                    "ROW_FIELD_MISSING",
                    f"该行只有 {len(text_cells)} 列，表头 {len(header_cells)} 列，缺列不补默认值",
                    source_ref,
                    line_no,
                    preview=" | ".join(text_cells)[:160],
                )
            )
            continue

        def cell(canonical: str, _cells: Sequence[str] = text_cells) -> str:
            idx = column_map.get(canonical)
            if idx is None or idx >= len(_cells):
                return ""
            return _cells[idx]

        interface_code = cell("interface_code")
        error_text = cell("error_text")
        if not interface_code or not error_text:
            result.failures.append(
                failure_for(
                    "ROW_REQUIRED_EMPTY",
                    "接口编码或错误描述为空，该行不可用",
                    source_ref,
                    line_no,
                    preview=" | ".join(text_cells)[:160],
                )
            )
            continue

        raw_code = cell("raw_error_code")
        normalized = normalize_error_code(raw_code, error_text)
        payload = cell("payload")
        digest = payload_digest(payload)
        if not digest:
            digest = degraded_digest(interface_code, raw_code, error_text)
            shape = ""
        else:
            shape = payload_shape(payload)

        event_time = _parse_time(cell("event_time"), ingest_ts)
        dedup_key = (digest, event_time)
        if dedup_key in seen_digests:
            result.duplicate_rows += 1
            continue
        seen_digests[dedup_key] = line_no

        result.events.append(
            FaultEvent(
                event_time=event_time,
                ingest_time=_parse_time(cell("ingest_time"), ingest_ts),
                interface_code=interface_code,
                caller_system=cell("caller_system"),
                raw_error_code=raw_code,
                normalized_error_code=normalized.normalized_error_code,
                error_text=error_text,
                payload_digest=digest,
                payload_shape=shape,
                source_ref=source_ref,
                source_line=line_no,
                batch_date=_batch_date_from(file_path, event_time),
                source_kind="file_drop",
                parse_status=ParseStatus.OK.value,
                normalize_status=normalized.status,
            )
        )

    return result


def _expand_merged_rows(sheet) -> List[List[object]]:
    """读出全部行并把合并单元格展开为「左上格的值填充整个合并区域」。

    openpyxl 对合并区域只给左上格赋值，其余格是 None；直接解析会让
    必填列出现空洞、把有效行误判成缺列行。这里一次性展开成稠密矩阵。
    """
    raw_rows = [list(row) for row in sheet.iter_rows(values_only=True)]
    if not raw_rows:
        return []
    merged_ranges = list(sheet.merged_cells.ranges)
    if not merged_ranges:
        return raw_rows

    width = max(len(r) for r in raw_rows)
    grid: List[List[object]] = [list(r) + [None] * (width - len(r)) for r in raw_rows]
    for rng in merged_ranges:
        top_left = grid[rng.min_row - 1][rng.min_col - 1] if rng.min_row <= len(grid) else None
        for row_idx in range(rng.min_row - 1, min(rng.max_row, len(grid))):
            for col_idx in range(rng.min_col - 1, min(rng.max_col, width)):
                if row_idx == rng.min_row - 1 and col_idx == rng.min_col - 1:
                    continue
                grid[row_idx][col_idx] = top_left
    return grid


class FileDropAdapter(SourceAdapter):
    """文件投递 adapter：投递目录里的单份 CSV / xlsx 错误流水。"""

    source_kind = "file_drop"

    def __init__(self, path: str | Path, *, ingest_time: Optional[str] = None) -> None:
        self.path = Path(path)
        self.ingest_time = ingest_time

    def collect_detail(self) -> CollectResult:
        read = read_drop_file(self.path, ingest_time=self.ingest_time)
        return CollectResult(
            source_ref=read.source_ref,
            source_kind=self.source_kind,
            events=read.events,
            failures=read.failures,
            total_rows=read.total_rows,
            duplicate_rows=read.duplicate_rows,
            skipped_rows=read.skipped_rows,
        )


def read_drop_dir(directory: str | Path, *, ingest_time: Optional[str] = None) -> List[DropReadResult]:
    """读取投递目录下的全部错误流水文件（CSV / xlsx），逐文件独立口径。

    单个文件坏不影响其它文件：坏文件抛出的 `AdapterError` 由调用方记录，
    本函数把「文件级失败」也收进各文件的 failures 清单返回。
    """
    drop_dir = Path(directory)
    if not drop_dir.is_dir():
        raise AdapterError("SOURCE_NOT_FOUND", f"投递目录不存在：{drop_dir}")
    results: List[DropReadResult] = []
    for file_path in sorted(drop_dir.iterdir()):
        if file_path.suffix.lower() not in (".csv", ".xlsx", ".txt", ".log"):
            continue
        try:
            results.append(read_drop_file(file_path, ingest_time=ingest_time))
        except AdapterError as exc:
            results.append(
                DropReadResult(
                    source_ref=file_path.name,
                    failures=[failure_for(exc.error_code, exc.message, file_path.name, 0)],
                )
            )
    return results
