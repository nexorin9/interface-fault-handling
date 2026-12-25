"""错误码标准化与请求报文摘要。

两条硬纪律：

1. **只落摘要不落报文原文**：请求报文取 sha256 前 16 位作 `payload_digest`，
   报文形状只留字段名，不留取值（spec.md §2.1）。
2. **标准化不覆盖原始码**：厂商原始码始终留在 `raw_error_code`；
   标准化结果单独成列。未命中别名表时保留原值并标「未知厂商码」，不猜语义。

别名表真源是 `alias_table.yaml`（任务 7，人工维护、每条带来源，无来源不写入）；
本模块内置的基线表仅作 YAML 缺失时的降级兜底（降级打 warning，不静默）。
未知厂商码保留原值标 `unknown_vendor`，并自动登记进待补清单供人工补录。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ifh.models import NormalizeStatus

logger = logging.getLogger("ifh.engine.normalize")

#: 别名表 YAML 真源路径（与模块同目录）。
ALIAS_TABLE_PATH = Path(__file__).resolve().with_name("alias_table.yaml")


class AliasTableError(RuntimeError):
    """别名表损坏或含无来源条目：硬失败，不静默降级（维护纪律）。"""


@dataclass(frozen=True)
class AliasEntry:
    """一条别名：厂商原始码 → 院内标准化码，带来源。"""

    raw: str
    normalized: str
    vendor: str
    source: str


@dataclass(frozen=True)
class DerivedEntry:
    """一条派生词法：文案关键词 → 标准化码，带来源。顺序即优先级。"""

    keyword: str
    normalized: str
    source: str


@dataclass(frozen=True)
class AliasTable:
    """装载后的别名表。"""

    version: int
    aliases: Tuple[AliasEntry, ...]
    derived: Tuple[DerivedEntry, ...]

    def alias_map(self) -> Dict[str, Tuple[str, str]]:
        return {e.raw: (e.normalized, f"{e.vendor} · {e.source}") for e in self.aliases}

    def derived_tuples(self) -> Tuple[Tuple[str, str, str], ...]:
        return tuple((e.keyword, e.normalized, e.source) for e in self.derived)


def _parse_alias_table(payload: Any, origin: str) -> AliasTable:
    """校验并解析 YAML 载荷：每条别名/派生词都必须带来源，缺来源拒载。"""
    if not isinstance(payload, dict):
        raise AliasTableError(f"别名表格式错误（{origin}）：顶层不是映射")
    aliases_raw = payload.get("aliases") or []
    derived_raw = payload.get("derived_keywords") or []
    aliases: List[AliasEntry] = []
    for i, item in enumerate(aliases_raw):
        if not isinstance(item, dict):
            raise AliasTableError(f"别名表第 {i + 1} 条不是映射（{origin}）")
        raw = str(item.get("raw", "")).strip()
        normalized = str(item.get("normalized", "")).strip()
        vendor = str(item.get("vendor", "")).strip()
        source = str(item.get("source", "")).strip()
        if not raw or not normalized:
            raise AliasTableError(f"别名表第 {i + 1} 条缺 raw/normalized（{origin}）")
        if not source or not vendor:
            raise AliasTableError(
                f"别名表第 {i + 1} 条（{raw}）缺来源说明（vendor/source）：无来源的别名不写入（{origin}）",
            )
        aliases.append(AliasEntry(raw=raw, normalized=normalized, vendor=vendor, source=source))
    derived: List[DerivedEntry] = []
    for i, item in enumerate(derived_raw):
        if not isinstance(item, dict):
            raise AliasTableError(f"派生词表第 {i + 1} 条不是映射（{origin}）")
        keyword = str(item.get("keyword", "")).strip()
        normalized = str(item.get("normalized", "")).strip()
        source = str(item.get("source", "")).strip()
        if not keyword or not normalized:
            raise AliasTableError(f"派生词表第 {i + 1} 条缺 keyword/normalized（{origin}）")
        if not source:
            raise AliasTableError(f"派生词表第 {i + 1} 条（{keyword}）缺来源说明（{origin}）")
        derived.append(DerivedEntry(keyword=keyword, normalized=normalized, source=source))
    return AliasTable(version=int(payload.get("version", 1)), aliases=tuple(aliases), derived=tuple(derived))


_TABLE_CACHE: Optional[AliasTable] = None
_TABLE_LOCK = threading.Lock()


def load_alias_table(path: Optional[Path] = None) -> AliasTable:
    """装载别名表（默认路径带缓存）。

    - YAML 缺失 → 降级内置基线表并打 warning（打包完整性问题，可观测不静默）；
    - YAML 损坏 / 含无来源条目 → 抛 ``AliasTableError`` 硬失败。
    """
    global _TABLE_CACHE
    target = Path(path) if path else ALIAS_TABLE_PATH
    with _TABLE_LOCK:
        if path is None and _TABLE_CACHE is not None:
            return _TABLE_CACHE
        try:
            import yaml  # noqa: PLC0415
        except ImportError as exc:
            raise AliasTableError(f"装载别名表需要 PyYAML：{exc}") from exc
        if not target.is_file():
            logger.warning("别名表 YAML 缺失（%s），降级使用内置基线表——请检查打包完整性", target)
            fallback = AliasTable(
                version=0,
                aliases=tuple(
                    AliasEntry(raw=k, normalized=v[0], vendor="内置基线", source=v[1])
                    for k, v in ALIAS_TABLE.items()
                ),
                derived=tuple(
                    DerivedEntry(keyword=k, normalized=c, source=n)
                    for k, c, n in DERIVED_CODES
                ),
            )
            return fallback
        try:
            payload = yaml.safe_load(target.read_text(encoding="utf-8"))
        except Exception as exc:
            raise AliasTableError(f"别名表 YAML 解析失败（{target}）：{exc}") from exc
        table = _parse_alias_table(payload, str(target))
        if path is None:
            _TABLE_CACHE = table
        return table


#: 未知厂商码待补清单（进程内登记；人工核对来源后补录进 alias_table.yaml）。
_PENDING_LOCK = threading.Lock()
_PENDING_REGISTRY: Dict[str, Dict[str, Any]] = {}


def register_unknown_vendor_code(raw_code: str, error_text: str = "", source_ref: str = "") -> None:
    """登记一个未知厂商码（同一码累计出现次数，保留首条样例文案与出处）。"""
    code = (raw_code or "").strip()
    if not code:
        return
    with _PENDING_LOCK:
        entry = _PENDING_REGISTRY.get(code)
        if entry is None:
            _PENDING_REGISTRY[code] = {
                "raw_code": code,
                "count": 1,
                "sample_text": (error_text or "")[:120],
                "source_refs": [source_ref] if source_ref else [],
            }
        else:
            entry["count"] += 1
            if source_ref and source_ref not in entry["source_refs"]:
                entry["source_refs"].append(source_ref)


def pending_unknown_codes() -> List[Dict[str, Any]]:
    """当前待补清单（按登记顺序）。"""
    with _PENDING_LOCK:
        return [dict(entry) for entry in _PENDING_REGISTRY.values()]


def clear_pending_registry() -> None:
    """清空待补清单（测试用）。"""
    with _PENDING_LOCK:
        _PENDING_REGISTRY.clear()


def dump_pending_aliases(path: Path) -> Path:
    """把待补清单落盘 YAML，供维护人审阅后补录进别名表。"""
    import yaml  # noqa: PLC0415

    payload = {
        "version": 1,
        "note": "未知厂商码待补清单：人工核对来源后补录进 alias_table.yaml 的 aliases；无来源不写入",
        "pending": pending_unknown_codes(),
    }
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


#: 摘要展示长度：sha256 前 16 位，足够做实体键又不至于把整份报文指纹暴露出去。
DIGEST_LENGTH = 16

#: 内置基线别名表（YAML 化之前的历史口径；**真源是 alias_table.yaml**）。
#: 保留用途：YAML 缺失时的降级兜底 + 审计对照。
ALIAS_TABLE: Dict[str, Tuple[str, str]] = {
    "ORA-12154": ("CONN_TIMEOUT", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    "ORA-01581": ("DEADLOCK", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    "ORA-01017": ("INVALID_CREDENTIAL", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    "ORA-00020": ("SESSION_LIMIT_EXCEEDED", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    "HTTP_502": ("BAD_GATEWAY", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    "HTTP_504": ("GATEWAY_TIMEOUT", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    "SQLTimeoutException": ("CONN_TIMEOUT", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    "SocketTimeoutException": ("CONN_TIMEOUT", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    # 任务 6 金标准驱动新增（来源在任务 7 逐条落到 alias_table.yaml）：
    "ORA-12535": ("CONN_TIMEOUT", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    "ORA-00060": ("LOCK_WAIT_TIMEOUT", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    "V-1001": ("FIELD_MISSING", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    "E502": ("BAD_GATEWAY", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    "AUTH-401": ("INVALID_CREDENTIAL", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    "POOL-01": ("CONN_POOL_EXHAUSTED", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    "LW-TIMEOUT": ("LOCK_WAIT_TIMEOUT", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    "MED-SESS-FULL": ("SESSION_LIMIT_EXCEEDED", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    "GW-TIMEOUT": ("GATEWAY_TIMEOUT", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
}

#: 无错误码时从错误文案派生的词法表（任务 24 会扩成完整词法基线）。
#: **顺序即优先级**：特指族（连接池/锁/会话/鉴权/报文/网关）在前，泛化超时族在后，
#: 避免「获取连接等待超时」被泛化的「超时」误派生成连接超时。
DERIVED_CODES: Tuple[Tuple[str, str, str], ...] = (
    ("连接池", "CONN_POOL_EXHAUSTED", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("无空闲连接", "CONN_POOL_EXHAUSTED", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("锁等待", "LOCK_WAIT_TIMEOUT", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("死锁", "DEADLOCK", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("会话已满", "SESSION_LIMIT_EXCEEDED", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("会话数达到上限", "SESSION_LIMIT_EXCEEDED", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("最大连接数", "SESSION_LIMIT_EXCEEDED", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("认证失败", "INVALID_CREDENTIAL", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("凭据无效", "INVALID_CREDENTIAL", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("用户名/口令无效", "INVALID_CREDENTIAL", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("缺少必填字段", "FIELD_MISSING", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("报文校验未过", "FIELD_MISSING", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("回传校验失败", "FIELD_MISSING", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("缺字段", "FIELD_MISSING", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("bad gateway", "BAD_GATEWAY", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("网关超时", "GATEWAY_TIMEOUT", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("gateway time-out", "GATEWAY_TIMEOUT", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("上游响应超时", "GATEWAY_TIMEOUT", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("连接超时", "CONN_TIMEOUT", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("timed out", "CONN_TIMEOUT", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
    ("握手失败", "CONN_TIMEOUT", "内置基线表 · 待补来源（任务 7 alias_table.yaml）"),
)

#: 未知厂商码的占位标记（原文保留在 raw_error_code，不改写）。
UNKNOWN_VENDOR_MARK = ""


@dataclass(frozen=True)
class NormalizeResult:
    """错误码标准化结果。"""

    normalized_error_code: str
    status: str
    source_note: str = ""

    @property
    def is_unknown(self) -> bool:
        return self.status == NormalizeStatus.UNKNOWN_VENDOR.value


def payload_digest(payload: str) -> str:
    """请求报文摘要：sha256 前 16 位。空报文返回空串（调用方需走退化口径）。"""
    if payload is None:
        return ""
    if not payload.strip():
        return ""
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:DIGEST_LENGTH]


def payload_shape(payload: str) -> str:
    """报文形状：只取字段名（嵌套用点号），不含任何取值。"""
    if not payload or not payload.strip():
        return ""
    try:
        parsed: Any = json.loads(payload)
    except (json.JSONDecodeError, TypeError, ValueError):
        return ""
    names: List[str] = []

    def walk(node: Any, prefix: str = "") -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                path = f"{prefix}{key}"
                names.append(path)
                walk(value, f"{path}.")
        elif isinstance(node, list) and node:
            walk(node[0], f"{prefix}[]. ")

    walk(parsed)
    return ",".join(sorted(set(names)))


def derive_error_code(error_text: str) -> Tuple[str, str]:
    """从错误文案派生标准化码；派生不出时返回空串。

    词法表来自 alias_table.yaml 的 ``derived_keywords``（顺序即优先级：
    特指族在前，泛化超时族在后，避免「获取连接等待超时」被误派生成连接超时）。
    """
    text = (error_text or "").lower()
    for keyword, code, note in load_alias_table().derived_tuples():
        if keyword.lower() in text:
            return code, note
    return "", ""


def normalize_error_code(
    raw_error_code: str,
    error_text: str = "",
    *,
    source_ref: str = "",
) -> NormalizeResult:
    """厂商原始码 → 院内标准化码。

    - 精确命中别名表 → 标准化码，状态「精确命中」。
    - 原始码为空 → 从错误文案派生，状态「由文案派生」。
    - 原始码非空但未命中 → **保留原值**，状态「未知厂商码」，
      并自动登记进别名表待补清单（不猜语义，待人工核对来源后补录）。

    ``source_ref`` 仅用于待补清单的出处留痕，不影响判定。
    """
    raw = (raw_error_code or "").strip()
    if raw:
        hit = load_alias_table().alias_map().get(raw)
        if hit:
            return NormalizeResult(hit[0], NormalizeStatus.EXACT.value, hit[1])
        register_unknown_vendor_code(raw, error_text, source_ref)
        return NormalizeResult(raw, NormalizeStatus.UNKNOWN_VENDOR.value, "别名表未收录，已进待补清单，待人工补录")

    derived, note = derive_error_code(error_text)
    if derived:
        return NormalizeResult(derived, NormalizeStatus.DERIVED.value, note)
    return NormalizeResult("", NormalizeStatus.UNKNOWN_VENDOR.value, "无错误码且文案无法派生，待人工补录")


#: 标准化码 → 故障类别（用于事实层分组与台账统计，不作判定依据）。
FAULT_KINDS: Tuple[Tuple[str, str], ...] = (
    ("CONN_", "连接类"),
    ("GATEWAY_TIMEOUT", "网关类"),
    ("BAD_GATEWAY", "网关类"),
    ("LOCK_", "锁等待类"),
    ("DEADLOCK", "锁等待类"),
    ("SESSION_LIMIT", "会话类"),
    ("INVALID_CREDENTIAL", "鉴权类"),
    ("FIELD_MISSING", "报文类"),
)


def fault_kind_for(normalized_error_code: str) -> str:
    """按标准化码给出故障类别；判不出时归「未分类」，不硬套。"""
    code = (normalized_error_code or "").upper()
    if not code:
        return "未分类"
    for prefix, kind in FAULT_KINDS:
        if code.startswith(prefix):
            return kind
    return "未分类"


def degraded_digest(interface_code: str, error_code: str, error_text: str) -> str:
    """报文缺失时的退化摘要：接口码 + 错误码 + 错误文案。

    退化口径必须稳定，否则同一事实在不同批次里会算出不同摘要。
    """
    seed = f"{interface_code}|{error_code}|{error_text}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:DIGEST_LENGTH]
