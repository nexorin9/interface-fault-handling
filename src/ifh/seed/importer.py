"""历史工单冷启动导入器（任务 55）：3–6 个月工单一次性变成可检索先例。

冷启动先例断供是本产品最大落地风险（spec.md / R2 依据 国卫办医发〔2018〕14 号
第九条信息系统故障应急预案）。本导入器：

- **读工单导出**（xlsx / csv，**容忍列名变体**：现场导出工具三家写法各不同，
  见 ``COLUMN_ALIASES``），映射为 ``fault_kind / error_text / handled_by /
  occurred_at / source_ref``；
- **出处列缺失的行不导入并计入跳过数**（R1：无出处的先例不得进事实层假装可
  追溯）；导入统计写入导入报告（总数/跳过数/错误数/按接口码分布）；
- **重复导入不重复落**：按 ``payload_digest + source_ref`` 幂等去重（任务 57
  的断点续跑在此基础上新增分片进度）；
- 导入的事实 ``source_kind="manual"``、状态「采集」，立即可被检索命中成为先例。

**无先例时拒判，不套旧结论**（R2）：导入器只负责把有出处的历史工单变成事实；
检索侧无命中时显示「首次出现 · 无先例」并拒绝套用旧结论（retrieve.evidence
的 ``no_precedent_note`` 口径），导入器不伪造先例。
"""

from __future__ import annotations

import csv
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ifh.engine.normalize import degraded_digest, fault_kind_for, normalize_error_code
from ifh.models import FactState, FaultFact, ParseStatus
from ifh.redaction import redact_text
from ifh.storage.store import EvidenceStore

_CST = timezone(timedelta(hours=8))

#: 列名变体归一：规范键 → 可接受的表头写法（现场三家导出工具 + 中英混写）。
#: 大小写不敏感、首尾空白剔除后匹配。
COLUMN_ALIASES: Dict[str, Tuple[str, ...]] = {
    "ticket_no": ("工单号", "ticket_no", "工单编号", "ticket", "单号"),
    "interface_code": ("接口编码", "interface_code", "接口", "interface", "接口代码"),
    "error_code": ("错误码", "error_code", "返回码", "error", "错误代码"),
    "error_text": ("错误描述", "error_msg", "异常信息", "error_text", "描述", "错误信息"),
    "handled_by": ("处理人", "handled_by", "处理人工号", "handler", "处置人"),
    "occurred_at": ("完成时间", "done_at", "处理时间", "occurred_at", "时间", "完成日期"),
    "source_ref": ("出处", "source", "出处编号", "source_ref", "来源", "工单出处"),
}

#: 规范键 → 表头归一键（反查用）。
_HEADER_TO_KEY: Dict[str, str] = {
    alias.lower(): key for key, aliases in COLUMN_ALIASES.items() for alias in aliases
}


def _now() -> str:
    return datetime.now(_CST).isoformat()


@dataclass
class ImportReport:
    """导入报告：总数 / 跳过数（缺出处）/ 重复数 / 错误数 / 按接口码分布。"""

    source_file: str = ""
    total_rows: int = 0
    imported: int = 0
    skipped_no_source: int = 0
    duplicates: int = 0
    errors: int = 0
    by_interface: Dict[str, int] = field(default_factory=dict)
    error_details: List[str] = field(default_factory=list)
    # 任务 57：断点续跑
    shard_size: int = 0
    resumed_from_shard: int = 0   # 本次从第几片续跑（之前片已提交，不重复处理）
    remaining_shards: int = 0     # 续跑后剩余片数（界面显示进度用）
    completed_shards: int = 0     # 累计完成片数（落 settings 进度）

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_file": self.source_file,
            "total_rows": self.total_rows,
            "imported": self.imported,
            "skipped_no_source": self.skipped_no_source,
            "duplicates": self.duplicates,
            "errors": self.errors,
            "by_interface": self.by_interface,
            "error_details": self.error_details,
            "shard_size": self.shard_size,
            "resumed_from_shard": self.resumed_from_shard,
            "remaining_shards": self.remaining_shards,
            "completed_shards": self.completed_shards,
        }

    def render(self) -> str:
        lines = [
            f"冷启动导入报告 · {self.source_file}",
            "-" * 48,
            f"  总行数：{self.total_rows}",
            f"  导入事实：{self.imported}",
            f"  跳过（缺出处，R1 不进事实层）：{self.skipped_no_source}",
            f"  重复（payload_digest+source_ref 幂等去重）：{self.duplicates}",
            f"  错误：{self.errors}",
        ]
        if self.by_interface:
            lines.append("  按接口码分布：")
            for interface, count in sorted(self.by_interface.items(), key=lambda kv: -kv[1]):
                lines.append(f"    - {interface or '（空）'}：{count}")
        if self.shard_size:
            lines.append(
                f"  分片续跑：片大小 {self.shard_size} · 从第 {self.resumed_from_shard} 片续跑 · "
                f"剩余 {self.remaining_shards} 片 · 累计完成 {self.completed_shards} 片"
            )
        for detail in self.error_details[:5]:
            lines.append(f"  ! {detail}")
        lines.append("-" * 48)
        return "\n".join(lines)


def _normalize_header(header: str) -> Optional[str]:
    """表头 → 规范键（大小写不敏感、剔空白）；不认的表头返回 None（忽略该列）。"""
    cleaned = (header or "").strip().lower()
    return _HEADER_TO_KEY.get(cleaned)


def read_tickets(path: Path) -> List[Dict[str, Any]]:
    """读工单导出（csv / xlsx），归一列名变体，返回规范键行列表。

    容忍：列名变体（中英/三家写法）、多余列（忽略）、缺列（该规范键为空串）。
    xlsx 读不了（无 openpyxl）时抛 AdapterError 口径的 ValueError，由调用方记错误。
    """
    path = Path(path)
    suffix = path.suffix.lower()
    rows: List[Dict[str, Any]] = []

    if suffix in (".xlsx", ".xlsm"):
        try:
            import openpyxl
        except ImportError as exc:  # pragma: no cover
            raise ValueError(f"读 xlsx 需要 openpyxl：{exc}") from exc
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
        sheet = workbook.active
        header_map: List[Optional[str]] = []
        for row_index, row in enumerate(sheet.iter_rows(values_only=True)):
            if row_index == 0:
                header_map = [_normalize_header(str(cell)) if cell is not None else None
                              for cell in row]
                continue
            record = {key: "" for key in COLUMN_ALIASES}
            for cell, key in zip(row, header_map):
                if key is not None:
                    record[key] = "" if cell is None else str(cell).strip()
            rows.append(record)
        workbook.close()
        return rows

    # csv（含 utf-8-sig BOM / GB18030 兜底）
    text = _read_csv_text(path)
    reader = csv.DictReader(text.splitlines())
    if not reader.fieldnames:
        return rows
    header_map = [_normalize_header(name) for name in reader.fieldnames]
    for raw_row in reader:
        record = {key: "" for key in COLUMN_ALIASES}
        for value, key in zip(raw_row.values(), header_map):
            if key is not None:
                record[key] = (value or "").strip()
        rows.append(record)
    return rows


def _read_csv_text(path: Path) -> str:
    """读 csv 文本：utf-8-sig → utf-8 → gb18030 依次兜底（现场编码不一）。"""
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


class TicketImporter:
    """历史工单导入器：读 → 映射 → 缺出处跳过 → 幂等去重 → 入库 → 报告。"""

    def __init__(self, store: EvidenceStore, *, batch_date: Optional[str] = None) -> None:
        self.store = store
        self.batch_date = batch_date or _now()[:10]
        self._existing_keys = self._load_existing_keys()

    def _load_existing_keys(self) -> set:
        """已入库事实的 (payload_digest, source_ref) 集合（幂等去重用）。"""
        rows = self.store.connect().execute(
            "SELECT payload_digest, source_ref FROM fault_facts WHERE source_kind = 'manual'",
        ).fetchall()
        return {(row["payload_digest"], row["source_ref"]) for row in rows}

    def _digest_for(self, record: Dict[str, Any]) -> str:
        """工单行的 payload_digest：出处 + 工单号 + 错误文案（稳定口径）。"""
        seed = "|".join([
            record.get("source_ref", ""),
            record.get("ticket_no", ""),
            record.get("error_text", ""),
        ])
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]

    def import_file(self, path: Path, *, report: Optional[ImportReport] = None) -> ImportReport:
        """导入一个工单导出文件；返回导入报告（总数/跳过/重复/错误/接口分布）。"""
        path = Path(path)
        rep = report or ImportReport(source_file=path.name)

        try:
            records = read_tickets(path)
        except Exception as exc:
            rep.errors += 1
            rep.error_details.append(f"读取失败：{exc}")
            return rep

        rep.total_rows = len(records)
        facts: List[FaultFact] = []
        for index, record in enumerate(records):
            source_ref = record.get("source_ref", "").strip()
            # R1：出处列缺失的行不导入并计入跳过数
            if not source_ref:
                rep.skipped_no_source += 1
                continue

            digest = self._digest_for(record)
            key = (digest, source_ref)
            # 幂等去重：重复导入不重复落
            if key in self._existing_keys:
                rep.duplicates += 1
                continue

            try:
                fact = self._to_fact(record, digest, source_ref, index)
            except Exception as exc:
                rep.errors += 1
                rep.error_details.append(f"第 {index + 1} 行映射失败：{exc}")
                continue

            facts.append(fact)
            self._existing_keys.add(key)
            interface = fact.interface_code or "（空）"
            rep.by_interface[interface] = rep.by_interface.get(interface, 0) + 1

        if facts:
            self.store.insert_facts_bulk(facts)
            rep.imported = len(facts)
        return rep

    # -- 任务 57：分片导入 + 断点续跑 ---------------------------------------

    def _progress_key(self, progress_id: str) -> str:
        return f"import_progress::{progress_id}"

    def _load_progress(self, progress_id: str) -> Dict[str, Any]:
        """从 settings 表读导入进度（片号/已导条数/游标）；无进度返回零值。"""
        import json as _json

        raw = self.store.get_setting(self._progress_key(progress_id), "")
        if not raw:
            return {"completed_shards": 0, "imported_so_far": 0, "cursor": 0}
        try:
            return _json.loads(raw)
        except (ValueError, TypeError):
            return {"completed_shards": 0, "imported_so_far": 0, "cursor": 0}

    def _save_progress(self, progress_id: str, *, completed_shards: int,
                       imported_so_far: int, cursor: int, total_shards: int) -> None:
        """进度落 settings 表（随库可查，界面显示进度与剩余片数用）。"""
        import json as _json

        self.store.set_setting(
            self._progress_key(progress_id),
            _json.dumps({
                "completed_shards": completed_shards,
                "imported_so_far": imported_so_far,
                "cursor": cursor,
                "total_shards": total_shards,
                "updated_at": _now(),
            }, ensure_ascii=False),
            note="冷启动导入进度（断点续跑游标）",
        )

    def import_sharded(
        self, path: Path, *, shard_size: int = 50, progress_id: Optional[str] = None,
    ) -> ImportReport:
        """分片导入 + 断点续跑：每片提交一次并记录进度，中断后按进度续跑。

        - 片号 < 已完成片数（settings 进度）→ 不重复处理（已导片跳过）；
        - 每片导入后 ``insert_facts_bulk`` 单事务提交 + 进度落 settings；
        - 同片重入按 ``payload_digest + source_ref`` 幂等去重（与 import_file 同口径）；
        - 报告含 ``resumed_from_shard`` / ``remaining_shards`` / ``completed_shards``。
        """
        path = Path(path)
        progress_id = progress_id or path.stem
        rep = ImportReport(source_file=path.name, shard_size=shard_size)

        try:
            records = read_tickets(path)
        except Exception as exc:
            rep.errors += 1
            rep.error_details.append(f"读取失败：{exc}")
            return rep

        rep.total_rows = len(records)
        shards = [records[i:i + shard_size] for i in range(0, len(records), shard_size)]
        total_shards = len(shards)
        progress = self._load_progress(progress_id)
        completed = int(progress.get("completed_shards", 0))
        rep.resumed_from_shard = completed
        rep.completed_shards = completed

        imported_so_far = int(progress.get("imported_so_far", 0))

        for shard_index, shard_rows in enumerate(shards):
            # 已导片不重复处理（断点续跑：跳过已完成片）
            if shard_index < completed:
                continue

            shard_facts: List[FaultFact] = []
            for offset, record in enumerate(shard_rows):
                global_index = shard_index * shard_size + offset
                source_ref = record.get("source_ref", "").strip()
                if not source_ref:
                    rep.skipped_no_source += 1
                    continue
                digest = self._digest_for(record)
                key = (digest, source_ref)
                if key in self._existing_keys:
                    rep.duplicates += 1
                    continue
                try:
                    fact = self._to_fact(record, digest, source_ref, global_index)
                except Exception as exc:
                    rep.errors += 1
                    rep.error_details.append(f"第 {global_index + 1} 行映射失败：{exc}")
                    continue
                shard_facts.append(fact)
                self._existing_keys.add(key)
                interface = fact.interface_code or "（空）"
                rep.by_interface[interface] = rep.by_interface.get(interface, 0) + 1

            # 每片提交一次（单事务）；提交成功后进度前移并落 settings
            if shard_facts:
                self.store.insert_facts_bulk(shard_facts)
            imported_so_far += len(shard_facts)
            rep.imported += len(shard_facts)
            rep.completed_shards = shard_index + 1
            self._save_progress(
                progress_id,
                completed_shards=shard_index + 1,
                imported_so_far=imported_so_far,
                cursor=(shard_index + 1) * shard_size,
                total_shards=total_shards,
            )

        rep.remaining_shards = max(0, total_shards - rep.completed_shards)
        return rep

    def _to_fact(self, record: Dict[str, Any], digest: str,
                 source_ref: str, index: int) -> FaultFact:
        """工单行 → 事实（fault_kind/error_text/handled_by/occurred_at/source_ref）。"""
        interface = record.get("interface_code", "").strip()
        raw_code = record.get("error_code", "").strip()
        error_text = redact_text(record.get("error_text", "").strip())
        normalize = normalize_error_code(raw_code, error_text, source_ref=source_ref)
        normalized_code = normalize.normalized_error_code
        fault_kind = fault_kind_for(normalized_code)
        occurred_at = record.get("occurred_at", "").strip() or self.batch_date
        handled_by = record.get("handled_by", "").strip()
        ticket_no = record.get("ticket_no", "").strip()

        fact_id = "fact-seed-" + hashlib.sha256(
            f"{source_ref}|{ticket_no}|{index}".encode("utf-8"),
        ).hexdigest()[:12]

        return FaultFact(
            fact_id=fact_id,
            event_time=occurred_at,
            ingest_time=_now(),
            interface_code=interface,
            caller_system="工单导入",
            raw_error_code=raw_code,
            normalized_error_code=normalized_code,
            error_text=error_text,
            payload_digest=digest,
            payload_shape="ticket",
            source_ref=source_ref,
            source_line=index + 2,  # 工单导出第 index 行（含表头偏移）
            batch_date=self.batch_date,
            source_kind="manual",
            parse_status=ParseStatus.OK.value,
            normalize_status=normalize.status,
            fault_kind=fault_kind,
            state=FactState.COLLECTED.value,
            created_at=_now(),
            summary=error_text[:60] or f"历史工单 {ticket_no}",
            handled_by=handled_by,
            receipt_id="",
            card_eligible=True,
        )
