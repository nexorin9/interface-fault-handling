"""结构化日志与稳定错误码（任务 53）：六类失败的统一可观测口径。

失败要可观测：取数 / 抽取 / 归并 / 检索 / 写回 / 模型六类失败各有**稳定错误码**
与**结构化日志**（JSON 行：时间、级别、错误码、模块、批次、耗时、脱敏上下文）。

纪律：

- **日志不含患者可识别明细**：上下文字段落库前一律过 ``redact_text``；
- **日志写 round 根 ``logs/`` 目录**，不写进项目子目录（``resolve_log_dir``
  向上找含 ``task.json`` 的 round 根，取其 ``logs/``）；
- **运行摘要命令**：本次运行各步骤条数 / 失败数 / 耗时（``RunSummary``）。

错误码命名：``<域>_<原因>`` 大写下划线，域前缀与六类一一对应，稳定不随版本变
（改动须记 progress.txt）。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from ifh.redaction import redact_text

_CST = timezone(timedelta(hours=8))

#: 六类失败域（错误码前缀 → 中文类别）。
FAILURE_CATEGORIES: Dict[str, str] = {
    "COLLECT": "取数",
    "EXTRACT": "抽取",
    "MERGE": "归并",
    "RETRIEVE": "检索",
    "WRITEBACK": "写回",
    "MODEL": "模型",
}

#: 稳定错误码表：码 → (域, 可读说明)。六类各有码，跨版本稳定。
ERROR_CODES: Dict[str, Dict[str, str]] = {
    # 取数
    "SOURCE_NOT_FOUND": {"category": "COLLECT", "message": "投递目录或源文件不存在"},
    "COLLECT_TIMEOUT": {"category": "COLLECT", "message": "采集超时（视图/接口等待过久）"},
    "ROW_UNDECODABLE": {"category": "COLLECT", "message": "行不可解码（既非 UTF-8 也非 GB18030）"},
    "CREDENTIAL_INVALID": {"category": "COLLECT", "message": "凭据无效（报凭据无效而非无历史，R8）"},
    # 抽取
    "EXTRACT_FIELD_MISSING": {"category": "EXTRACT", "message": "报文字段缺失，抽取失败"},
    "EXTRACT_SCHEMA_MISMATCH": {"category": "EXTRACT", "message": "报文结构与模板不匹配"},
    # 归并
    "MERGE_KEY_CONFLICT": {"category": "MERGE", "message": "归簇键冲突（同键异源）"},
    "MERGE_CONFIDENCE_LOW": {"category": "MERGE", "message": "归并置信度过低，转人工"},
    # 检索
    "RETRIEVE_NO_PRECEDENT": {"category": "RETRIEVE", "message": "无先例（拒判，不套旧结论，R2）"},
    "RETRIEVE_INDEX_STALE": {"category": "RETRIEVE", "message": "检索索引过期，需重建"},
    # 写回
    "WRITEBACK_NOT_CONFIRMED": {"category": "WRITEBACK", "message": "未人工勾选，写回禁用"},
    "WRITEBACK_DEGRADED": {"category": "WRITEBACK", "message": "模型降级期写回禁用"},
    "IDEMPOTENCY_409_IN_FLIGHT": {"category": "WRITEBACK", "message": "幂等键在途，拒绝重复提交"},
    "IDEMPOTENCY_422_FINGERPRINT": {"category": "WRITEBACK", "message": "同键异指纹，批次输入变化交人工"},
    "ITSM_TIMEOUT": {"category": "WRITEBACK", "message": "ITSM 写回超时"},
    "ITSM_NO_RECEIPT": {"category": "WRITEBACK", "message": "ITSM 未返回回执号，不臆造存储确认"},
    # 模型
    "MODEL_UNREACHABLE": {"category": "MODEL", "message": "模型服务不可达，降级为精确错误码匹配"},
    "MODEL_RATE_LIMITED": {"category": "MODEL", "message": "模型限流（429），退避重试"},
    "MODEL_SCHEMA_FAIL": {"category": "MODEL", "message": "模型输出不符合 FACTS_SCHEMA"},
}

#: 级别。
LEVEL_INFO = "info"
LEVEL_WARN = "warn"
LEVEL_ERROR = "error"


def resolve_log_dir(start: Optional[Path] = None) -> Path:
    """日志目录：向上找含 ``task.json`` 的 round 根，取其 ``logs/``。

    找不到 round 根时回落到 ``<产品目录>/out/logs``（保证可写，不静默丢日志）。
    """
    current = (start or Path(__file__).resolve()).parent
    for candidate in [current, *current.parents]:
        if (candidate / "task.json").exists():
            log_dir = candidate / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            return log_dir
    fallback = Path.cwd() / "out" / "logs"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def category_of(error_code: str) -> str:
    """错误码 → 六类中文类别（未知码归「其他」，不静默）。"""
    entry = ERROR_CODES.get(error_code)
    if entry is None:
        prefix = error_code.split("_", 1)[0]
        if prefix in FAILURE_CATEGORIES:
            return FAILURE_CATEGORIES[prefix]
        return "其他"
    return FAILURE_CATEGORIES.get(entry["category"], "其他")


@dataclass
class RunSummary:
    """本次运行各步骤的条数 / 失败数 / 耗时（运行摘要命令的数据源）。"""

    steps: List[Dict[str, Any]] = field(default_factory=list)
    started_at: str = field(default_factory=lambda: datetime.now(_CST).isoformat())

    def add_step(self, name: str, *, count: int = 0, failures: int = 0,
                 duration_ms: int = 0, error_codes: Optional[List[str]] = None) -> None:
        self.steps.append({
            "step": name, "count": int(count), "failures": int(failures),
            "duration_ms": int(duration_ms), "error_codes": error_codes or [],
        })

    @property
    def total_count(self) -> int:
        return sum(step["count"] for step in self.steps)

    @property
    def total_failures(self) -> int:
        return sum(step["failures"] for step in self.steps)

    @property
    def total_duration_ms(self) -> int:
        return sum(step["duration_ms"] for step in self.steps)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "started_at": self.started_at,
            "steps": self.steps,
            "total_count": self.total_count,
            "total_failures": self.total_failures,
            "total_duration_ms": self.total_duration_ms,
        }

    def render(self) -> str:
        """人类可读摘要（CLI 输出用）：各步骤条数/失败/耗时 + 合计。"""
        lines = [f"运行摘要（{self.started_at}）", "-" * 48]
        for step in self.steps:
            codes = f" · 错误码 {','.join(step['error_codes'])}" if step["error_codes"] else ""
            lines.append(
                f"  {step['step']:<12} 条数 {step['count']:>6} · 失败 {step['failures']:>4}"
                f" · 耗时 {step['duration_ms']:>6} ms{codes}"
            )
        lines.append("-" * 48)
        lines.append(
            f"  合计         条数 {self.total_count:>6} · 失败 {self.total_failures:>4}"
            f" · 耗时 {self.total_duration_ms:>6} ms"
        )
        return "\n".join(lines)


class StructuredLogger:
    """结构化日志（JSON 行）：时间/级别/错误码/模块/批次/耗时/脱敏上下文。

    - 上下文落盘前过 ``redact_text``（日志不含姓名/住院号/手机号等可识别明细）；
    - 写入 ``resolve_log_dir()`` 下的日志文件（round 根 ``logs/``，不进项目子目录）；
    - ``log_failure`` 按六类错误码记 ``error`` 级，未知码不静默（归「其他」并告警）。
    """

    def __init__(self, log_dir: Optional[Path] = None, *, filename: str = "structured.jsonl",
                 batch: str = "") -> None:
        self.log_dir = Path(log_dir) if log_dir is not None else resolve_log_dir()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.log_dir / filename
        self.batch = batch
        self._buffer: List[Dict[str, Any]] = []  # 测试可断言的内存副本

    def _emit(self, level: str, *, error_code: str = "", module: str = "",
              duration_ms: int = 0, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        entry = {
            "ts": datetime.now(_CST).isoformat(),
            "level": level,
            "error_code": error_code,
            "category": category_of(error_code) if error_code else "",
            "module": module,
            "batch": self.batch,
            "duration_ms": int(duration_ms),
            # 上下文脱敏后落盘（日志不含患者可识别明细）
            "context": {k: redact_text(str(v)) for k, v in (context or {}).items()},
        }
        line = json.dumps(entry, ensure_ascii=False)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        self._buffer.append(entry)
        return entry

    def log_info(self, module: str, *, duration_ms: int = 0,
                 context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self._emit(LEVEL_INFO, module=module, duration_ms=duration_ms, context=context)

    def log_warn(self, module: str, *, error_code: str = "", duration_ms: int = 0,
                 context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self._emit(LEVEL_WARN, error_code=error_code, module=module,
                          duration_ms=duration_ms, context=context)

    def log_failure(self, error_code: str, module: str, *, duration_ms: int = 0,
                    context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """记一条失败（六类错误码之一）；上下文脱敏后落 JSON 行。"""
        entry = self._emit(LEVEL_ERROR, error_code=error_code, module=module,
                           duration_ms=duration_ms, context=context)
        if error_code not in ERROR_CODES:
            # 未知码不静默：顶层标注（不过脱敏），便于补码
            entry["unknown_error_code"] = True
        return entry

    @property
    def entries(self) -> List[Dict[str, Any]]:
        return list(self._buffer)

    def read_lines(self) -> List[Dict[str, Any]]:
        """读回日志文件（JSON 行逐行解析）。"""
        if not self.path.exists():
            return []
        rows = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows