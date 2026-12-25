"""五表证据库存储层（任务 32）：事实 / 批次 / 检索审计 / 写回操作账 / 设置。

- 迁移版本表 ``schema_migrations`` 驱动升级：从版本 0 迁到版本 1 **可重跑且幂等**
  （``CREATE TABLE IF NOT EXISTS`` + 版本表查重，连跑两次结构一致）；
- 字段映射说明（repo_id/session_id → interface_code/batch_date，kind → fault_kind，
  memory_id → fact_id）落在 ``schema.sql`` 注释与本模块 ``FIELD_MAPPING`` 常量，
  随库可查；
- 库文件位置由调用方决定（spec.md §9：用户数据目录，Windows %LOCALAPPDATA% /
  macOS ~/Library/Application Support）；本模块只管连接与迁移；
- 只增不改的**触发器纪律**（UPDATE/DELETE 拒绝 + 审计）在任务 33 的迁移 v2 落地。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ifh.engine.tokenize import fts_tokens_text, register_fts_function
from ifh.models import FaultFact

_CST = timezone(timedelta(hours=8))

SCHEMA_PATH = Path(__file__).resolve().with_name("schema.sql")

#: 当前 schema 版本：v1 五表基线（任务 32）；v2 只增不改触发器 + FTS5（任务 33）。
SCHEMA_VERSION = 2

SCHEMA_V2_PATH = Path(__file__).resolve().with_name("schema_v2.sql")

#: 字段映射说明（源产品语汇 → 本院语汇），落库可查（settings 表 field_mapping 键）。
FIELD_MAPPING: Dict[str, str] = {
    "repo_id": "interface_code",
    "session_id": "batch_date",
    "kind": "fault_kind",
    "memory_id": "fact_id",
}


def _now() -> str:
    return datetime.now(_CST).isoformat()


class StorageError(RuntimeError):
    """存储层错误：库损坏、迁移失败等，硬失败不静默。"""


class EvidenceStore:
    """五表证据库（SQLite 单文件）。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # 线程感知连接：后台 worker 线程与界面线程各持自己的连接
        # （SQLite 连接默认线程绑定；任务 12 的采集 worker 在后台线程写库）。
        self._local = threading.local()
        self._all_connections: list = []

    # -- 连接与迁移 ---------------------------------------------------------

    def connect(self) -> sqlite3.Connection:
        connection = getattr(self._local, "connection", None)
        if connection is None:
            connection = sqlite3.connect(str(self.db_path))
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            # 分词函数以 deterministic 注册：v2 的 FTS 同步触发器要在库内调用它
            register_fts_function(connection)
            self._local.connection = connection
            self._all_connections.append(connection)
        return connection

    def close(self) -> None:
        for connection in self._all_connections:
            try:
                connection.close()
            except Exception:  # pragma: no cover - 已关闭连接兜底
                pass
        self._all_connections.clear()
        self._local.connection = None

    def migrate(self) -> int:
        """幂等迁移：连跑两次结果一致。返回当前版本。"""
        connection = self.connect()
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
        connection.executescript(schema_sql)

        row = connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1",
        ).fetchone()
        current = int(row["version"]) if row else 0

        if current < 1:
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (1, _now(), "五表证据库基线：事实/批次/检索审计/写回操作账/设置 + 索引"),
            )
            # 字段映射说明落 settings，随库可查
            connection.execute(
                "INSERT OR REPLACE INTO settings (key, value, note, updated_at) VALUES (?, ?, ?, ?)",
                ("field_mapping", json.dumps(FIELD_MAPPING, ensure_ascii=False),
                 "源产品语汇 → 本院语汇（repo_id/session_id → interface_code/batch_date，kind → fault_kind，memory_id → fact_id）",
                 _now()),
            )
            current = 1

        if current < 2:
            # v2：只增不改触发器 + FTS5 虚表与同步触发器（CREATE ... IF NOT EXISTS 幂等）
            connection.executescript(SCHEMA_V2_PATH.read_text(encoding="utf-8"))
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
                (2, _now(), "只增不改触发器（UPDATE/DELETE 拒绝）+ append_violations 审计表 + FTS5 虚表与同步触发器"),
            )
            current = 2
        connection.commit()
        return current

    def version(self) -> int:
        row = self.connect().execute(
            "SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1",
        ).fetchone()
        return int(row["version"]) if row else 0

    # -- 事实表 -------------------------------------------------------------

    def insert_fact(self, fact: FaultFact) -> None:
        """追加一条事实。fact_id 主键唯一——重复插入抛 IntegrityError（只增不覆写）。"""
        self.insert_facts_bulk([fact])

    def insert_facts_bulk(self, facts: Sequence[FaultFact]) -> int:
        """批量追加事实：单事务 executemany（10^5 级压力集导入用；FTS 同步触发器逐行生效）。

        返回写入条数。任一事实违反只增约束（重复 fact_id）整批回滚——失败不静默。
        """
        connection = self.connect()
        columns = (
            "fact_id, event_time, ingest_time, interface_code, caller_system, "
            "raw_error_code, normalized_error_code, error_text, payload_digest, "
            "payload_shape, source_ref, source_line, batch_date, source_kind, "
            "parse_status, normalize_status, fault_kind, state, created_at, "
            "summary, handled_by, receipt_id, card_eligible, "
            "corrected_from_fact_id, is_correction"
        )
        placeholders = ", ".join(f":{name.strip()}" for name in columns.split(","))
        sql = f"INSERT INTO fault_facts ({columns}) VALUES ({placeholders})"
        rows = []
        for fact in facts:
            data = fact.to_dict()
            data["card_eligible"] = 1 if fact.card_eligible else 0
            data["corrected_from_fact_id"] = ""
            data["is_correction"] = 0
            rows.append(data)
        connection.executemany(sql, rows)
        connection.commit()
        return len(rows)

    def insert_correction(self, original: FaultFact, corrected: FaultFact) -> None:
        """更正＝追加一条新事实并指向被更正事实（R7：原记录保留，不改不删）。"""
        payload = corrected.to_dict()
        payload["corrected_from_fact_id"] = original.fact_id
        payload["is_correction"] = 1
        self.connect().execute(
            """
            INSERT INTO fault_facts (
                fact_id, event_time, ingest_time, interface_code, caller_system,
                raw_error_code, normalized_error_code, error_text, payload_digest,
                payload_shape, source_ref, source_line, batch_date, source_kind,
                parse_status, normalize_status, fault_kind, state, created_at,
                summary, handled_by, receipt_id, card_eligible,
                corrected_from_fact_id, is_correction
            ) VALUES (
                :fact_id, :event_time, :ingest_time, :interface_code, :caller_system,
                :raw_error_code, :normalized_error_code, :error_text, :payload_digest,
                :payload_shape, :source_ref, :source_line, :batch_date, :source_kind,
                :parse_status, :normalize_status, :fault_kind, :state, :created_at,
                :summary, :handled_by, :receipt_id, :card_eligible,
                :corrected_from_fact_id, :is_correction
            )
            """,
            {**payload, "card_eligible": 1 if corrected.card_eligible else 0},
        )
        self.connect().commit()

    def get_fact(self, fact_id: str) -> Optional[FaultFact]:
        row = self.connect().execute(
            "SELECT * FROM fault_facts WHERE fact_id = ?", (fact_id,),
        ).fetchone()
        return _row_to_fact(row) if row else None

    def fetch_facts(
        self,
        *,
        interface_code: Optional[str] = None,
        normalized_error_code: Optional[str] = None,
        batch_date: Optional[str] = None,
        source_kind: Optional[str] = None,
        state: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[FaultFact]:
        clauses: List[str] = []
        params: Dict[str, Any] = {}
        if interface_code:
            clauses.append("interface_code = :interface_code")
            params["interface_code"] = interface_code
        if normalized_error_code:
            clauses.append("normalized_error_code = :normalized_error_code")
            params["normalized_error_code"] = normalized_error_code
        if batch_date:
            clauses.append("batch_date = :batch_date")
            params["batch_date"] = batch_date
        if source_kind:
            clauses.append("source_kind = :source_kind")
            params["source_kind"] = source_kind
        if state:
            clauses.append("state = :state")
            params["state"] = state
        sql = "SELECT * FROM fault_facts"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY event_time DESC"
        if limit:
            sql += " LIMIT :limit"
            params["limit"] = limit
        rows = self.connect().execute(sql, params).fetchall()
        return [_row_to_fact(row) for row in rows]

    def fact_count(self) -> int:
        row = self.connect().execute("SELECT COUNT(*) AS n FROM fault_facts").fetchone()
        return int(row["n"])

    # -- 只增不改的越权拦截与审计（任务 33） ---------------------------------

    def attempt_update_fact(self, fact_id: str, *, operator: str = "", **changes: Any) -> None:
        """尝试越权 UPDATE：被数据库层触发器拒绝，并落 append_violations 审计。

        触发器内 RAISE(ABORT) 会回滚本语句的全部改动（含触发器自身的审计写入），
        所以审计落在语句之外：捕获拒绝异常后单独写审计表，再把异常抛给调用方。
        """
        connection = self.connect()
        set_clause = ", ".join(f"{key} = ?" for key in changes)
        try:
            connection.execute(
                f"UPDATE fault_facts SET {set_clause} WHERE fact_id = ?",
                (*changes.values(), fact_id),
            )
            connection.commit()
        except (sqlite3.IntegrityError, sqlite3.OperationalError) as exc:
            self._audit_append_violation(fact_id, "UPDATE", operator, str(exc))
            raise
        raise StorageError("越权 UPDATE 竟然成功了——只增不改触发器失效，这是事故")

    def attempt_delete_fact(self, fact_id: str, *, operator: str = "") -> None:
        """尝试越权 DELETE：被数据库层触发器拒绝，并落审计。"""
        connection = self.connect()
        try:
            connection.execute("DELETE FROM fault_facts WHERE fact_id = ?", (fact_id,))
            connection.commit()
        except (sqlite3.IntegrityError, sqlite3.OperationalError) as exc:
            self._audit_append_violation(fact_id, "DELETE", operator, str(exc))
            raise
        raise StorageError("越权 DELETE 竟然成功了——只增不改触发器失效，这是事故")

    def _audit_append_violation(self, fact_id: str, action: str, operator: str, reason: str) -> None:
        connection = self.connect()
        connection.execute(
            """
            INSERT INTO append_violations (object_table, object_id, action, operator, reason, created_at)
            VALUES ('fault_facts', ?, ?, ?, ?, ?)
            """,
            (fact_id, action, operator, reason[:300], _now()),
        )
        connection.commit()

    def append_violations(self) -> List[Dict[str, Any]]:
        rows = self.connect().execute(
            "SELECT * FROM append_violations ORDER BY violation_id",
        ).fetchall()
        return [dict(row) for row in rows]

    # -- FTS5 检索与索引重建（任务 33） --------------------------------------

    def rebuild_fts(self) -> int:
        """从事实表全量重建 FTS5 索引；重建前后检索结果集必须一致。"""
        connection = self.connect()
        connection.execute("DELETE FROM fault_facts_fts")
        rows = connection.execute(
            "SELECT fact_id, error_text, summary, interface_code, raw_error_code, "
            "normalized_error_code, payload_shape FROM fault_facts ORDER BY rowid",
        ).fetchall()
        connection.executemany(
            "INSERT INTO fault_facts_fts (fact_id, tokens) VALUES (?, ?)",
            [(row["fact_id"], fts_tokens_text(
                row["error_text"], row["summary"], row["interface_code"],
                row["raw_error_code"], row["normalized_error_code"], row["payload_shape"],
            )) for row in rows],
        )
        connection.commit()
        return len(rows)

    def fts_search(self, text: str, *, limit: int = 50) -> List[Dict[str, Any]]:
        """FTS5 检索：词典+二元组分词后按 token AND 匹配。

        返回字段：``fact_id`` / ``score``（bm25 原始排序值，越小越相关）/
        ``relevance``（反转后越大越相关）/ ``normalized_score``（按语料分位
        折算到 0–1，任务 38 融合用）。结果按相关度降序稳定排序。

        查询语法转义见 ``tokenize.build_match_expression``：用户输入里的引号/括号/
        保留字不会把检索打挂；空查询与纯符号查询返回空列表（不发起 MATCH）。
        """
        from ifh.engine.bm25 import annotate_hits
        from ifh.engine.tokenize import build_match_expression

        expression = build_match_expression(text)
        if not expression:
            return []
        rows = self.connect().execute(
            "SELECT fact_id, bm25(fault_facts_fts) AS score FROM fault_facts_fts "
            "WHERE fault_facts_fts MATCH ? ORDER BY score LIMIT ?",
            (expression, limit),
        ).fetchall()
        return annotate_hits([dict(row) for row in rows])

    # -- 批次表 -------------------------------------------------------------

    def insert_batch(self, batch: Mapping[str, Any]) -> None:
        connection = self.connect()
        connection.execute(
            """
            INSERT OR REPLACE INTO fault_batches (
                batch_id, batch_date, source_kind, source_ref, total_rows, collected,
                failures, duplicate_rows, skipped_rows, collect_state, interrupt_reason,
                started_at, finished_at, summary_json
            ) VALUES (
                :batch_id, :batch_date, :source_kind, :source_ref, :total_rows, :collected,
                :failures, :duplicate_rows, :skipped_rows, :collect_state, :interrupt_reason,
                :started_at, :finished_at, :summary_json
            )
            """,
            {
                "batch_id": batch["batch_id"],
                "batch_date": batch.get("batch_date", ""),
                "source_kind": batch.get("source_kind", ""),
                "source_ref": batch.get("source_ref", ""),
                "total_rows": int(batch.get("total_rows", 0)),
                "collected": int(batch.get("collected", 0)),
                "failures": int(batch.get("failures", 0)),
                "duplicate_rows": int(batch.get("duplicate_rows", 0)),
                "skipped_rows": int(batch.get("skipped_rows", 0)),
                "collect_state": batch.get("collect_state", "已采到"),
                "interrupt_reason": batch.get("interrupt_reason", ""),
                "started_at": batch.get("started_at", ""),
                "finished_at": batch.get("finished_at", _now()),
                "summary_json": json.dumps(batch.get("summary", {}), ensure_ascii=False),
            },
        )
        connection.commit()

    def fetch_batches(self, *, batch_date: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM fault_batches"
        params: Dict[str, Any] = {}
        if batch_date:
            sql += " WHERE batch_date = :batch_date"
            params["batch_date"] = batch_date
        sql += " ORDER BY started_at DESC"
        return [dict(row) for row in self.connect().execute(sql, params).fetchall()]

    # -- 检索审计 -----------------------------------------------------------

    def log_retrieval(
        self,
        *,
        fact_id: str,
        query: Mapping[str, Any],
        rank: int,
        score: float,
        context_chars: int = 0,
        queried_by: str = "",
    ) -> None:
        connection = self.connect()
        connection.execute(
            """
            INSERT INTO retrievals (
                fact_id, query_interface, query_error_code, query_keyword, query_batch,
                rank, score, context_chars, queried_by, queried_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                fact_id,
                str(query.get("interface_code") or ""),
                str(query.get("normalized_error_code") or ""),
                str(query.get("keyword") or ""),
                str(query.get("batch_date") or ""),
                rank, float(score), int(context_chars), queried_by, _now(),
            ),
        )
        connection.commit()

    def who_cited(self, fact_id: str) -> List[Dict[str, Any]]:
        """按先例反查「谁引用过」：引用时间、引用人工号、当时的查询条件。"""
        rows = self.connect().execute(
            """
            SELECT retrieval_id, queried_by, queried_at, rank, score,
                   query_interface, query_error_code, query_keyword, query_batch
            FROM retrievals WHERE fact_id = ? ORDER BY queried_at DESC
            """,
            (fact_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    # -- 写回操作账 ---------------------------------------------------------

    def log_writeback_op(self, op: Mapping[str, Any]) -> str:
        connection = self.connect()
        op_id = str(op.get("op_id") or f"op-{_now()}")
        connection.execute(
            """
            INSERT INTO writeback_ops (
                op_id, action, object_type, object_id, result, error_code, operator,
                idempotency_key, request_id, duration_ms, attempts, detail, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                op_id,
                str(op.get("action", "")),
                str(op.get("object_type", "")),
                str(op.get("object_id", "")),
                str(op.get("result", "")),
                str(op.get("error_code", "")),
                str(op.get("operator", "")),
                str(op.get("idempotency_key", "")),
                str(op.get("request_id", "")),
                int(op.get("duration_ms", 0)),
                int(op.get("attempts", 0)),
                str(op.get("detail", "")),
                str(op.get("created_at") or _now()),
            ),
        )
        connection.commit()
        return op_id

    def fetch_ops(self, *, object_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM writeback_ops"
        params: Dict[str, Any] = {}
        if object_id:
            sql += " WHERE object_id = :object_id"
            params["object_id"] = object_id
        sql += " ORDER BY created_at DESC LIMIT :limit"
        params["limit"] = limit
        return [dict(row) for row in self.connect().execute(sql, params).fetchall()]

    # -- 设置表 -------------------------------------------------------------

    def get_setting(self, key: str, default: str = "") -> str:
        row = self.connect().execute(
            "SELECT value FROM settings WHERE key = ?", (key,),
        ).fetchone()
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str, note: str = "") -> None:
        connection = self.connect()
        connection.execute(
            "INSERT OR REPLACE INTO settings (key, value, note, updated_at) VALUES (?, ?, ?, ?)",
            (key, str(value), note, _now()),
        )
        connection.commit()


def _row_to_fact(row: sqlite3.Row) -> FaultFact:
    data = dict(row)
    data.pop("corrected_from_fact_id", None)
    data.pop("is_correction", None)
    data["card_eligible"] = bool(data.get("card_eligible", 1))
    known = {f for f in FaultFact.__dataclass_fields__}
    return FaultFact(**{k: v for k, v in data.items() if k in known})
