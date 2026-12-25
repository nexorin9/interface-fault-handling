"""操作账与检索审计（任务 13）：谁在何时引用了哪条先例。

审计是依据卡的**附带能力**而非主形态（不做准入门禁、不加一屏看板、不做审计
回放）。它真正回答两件事：

1. **这条结论当初是凭什么被认下来的**——检索审计（``retrievals`` 表）：一次
   检索落一条，记 ``fact_id / rank / score / context_chars / 查询条件摘要 /
   引用人工号 / 引用时间``；
2. **现在谁在引用它**——按先例反查（``who_cited``）：给定 ``fact_id`` 列出
   引用时间、引用人、当时的查询条件。

操作账（``writeback_ops`` 表）记动作：采集 / 抽取 / 归并 / 检索 / 写回 / 模型
六类动作各有 ``action / object_type / object_id / result / error_code /
operator / created_at``；**失败动作也落账**（不静默）。

**只增不改**：两张审计表与事实层同一套触发器纪律（``schema_v2.sql`` 的
``trg_retrievals_no_update/delete`` 与 ``trg_writeback_ops_no_update/delete``
对 UPDATE/DELETE 一律 ``RAISE(ABORT)``），更正只能追加新行——审计证据不可篡改。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ifh.storage.store import EvidenceStore

#: 审计动作六类（与操作账 ``action`` 字段口径一致，任务 53 错误码同族）。
AUDIT_ACTIONS = ("collect", "extract", "merge", "retrieval", "writeback", "model")


@dataclass(frozen=True)
class Citation:
    """一次先例引用：谁、何时、用什么查询条件引用了哪条事实。"""

    fact_id: str
    queried_by: str
    queried_at: str
    rank: int
    score: float
    query_interface: str
    query_error_code: str
    query_keyword: str
    query_batch: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fact_id": self.fact_id, "queried_by": self.queried_by,
            "queried_at": self.queried_at, "rank": self.rank, "score": self.score,
            "query_interface": self.query_interface,
            "query_error_code": self.query_error_code,
            "query_keyword": self.query_keyword, "query_batch": self.query_batch,
        }


class AuditLedger:
    """操作账 + 检索审计的统一入口（薄层，SQL 在 ``EvidenceStore``）。"""

    def __init__(self, store: EvidenceStore) -> None:
        self.store = store

    # -- 检索审计 -----------------------------------------------------------

    def record_search_audit(
        self,
        hits: Sequence[Any],
        query: Mapping[str, Any],
        *,
        queried_by: str = "",
    ) -> int:
        """一次检索落 N 条检索审计（每个命中事实一条）：fact_id/rank/score/
        context_chars/查询条件摘要/引用人工号。返回落账条数。

        ``hits`` 是检索层命中（含 ``fact_id``/``score``/``rank``/``context_chars``
        或可推导这些字段的对象）；查询条件取 ``query`` 的四过滤面摘要。
        """
        logged = 0
        for rank, hit in enumerate(hits, start=1):
            fact_id = self._hit_attr(hit, "fact_id")
            if not fact_id:
                continue
            score = float(self._hit_attr(hit, "score") or 0.0)
            context_chars = int(self._hit_attr(hit, "context_chars") or 0)
            self.store.log_retrieval(
                fact_id=fact_id,
                query=query,
                rank=int(getattr(hit, "rank", 0) or rank),
                score=score,
                context_chars=context_chars,
                queried_by=queried_by,
            )
            logged += 1
        return logged

    def log_retrieval(
        self, *, fact_id: str, query: Mapping[str, Any], rank: int,
        score: float, context_chars: int = 0, queried_by: str = "",
    ) -> None:
        """单条检索审计（直接指定字段）。"""
        self.store.log_retrieval(
            fact_id=fact_id, query=query, rank=rank, score=score,
            context_chars=context_chars, queried_by=queried_by,
        )

    def who_cited(self, fact_id: str) -> List[Citation]:
        """按先例反查「谁引用过」：引用时间、引用人、当时的查询条件。"""
        rows = self.store.who_cited(fact_id)
        return [
            Citation(
                fact_id=fact_id,
                queried_by=row["queried_by"],
                queried_at=row["queried_at"],
                rank=row["rank"],
                score=row["score"],
                query_interface=row["query_interface"],
                query_error_code=row["query_error_code"],
                query_keyword=row["query_keyword"],
                query_batch=row["query_batch"],
            )
            for row in rows
        ]

    # -- 操作账 -------------------------------------------------------------

    def log_operation(
        self,
        *,
        action: str,
        object_type: str,
        object_id: str,
        result: str,
        error_code: str = "",
        operator: str = "",
        detail: str = "",
        idempotency_key: str = "",
        request_id: str = "",
        duration_ms: int = 0,
        attempts: int = 0,
    ) -> str:
        """落一条操作账（成功与失败动作都落，不静默）。返回 op_id。"""
        if action not in AUDIT_ACTIONS:
            raise ValueError(f"审计动作必须是六类之一 {AUDIT_ACTIONS}：{action}")
        return self.store.log_writeback_op({
            "action": action, "object_type": object_type, "object_id": object_id,
            "result": result, "error_code": error_code, "operator": operator,
            "detail": detail, "idempotency_key": idempotency_key,
            "request_id": request_id, "duration_ms": duration_ms, "attempts": attempts,
        })

    def operations(
        self, *, object_id: Optional[str] = None, action: Optional[str] = None,
        result: Optional[str] = None, limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """查操作账（可按对象/动作/结果过滤）。"""
        rows = self.store.fetch_ops(object_id=object_id, limit=limit)
        if action is not None:
            rows = [r for r in rows if r["action"] == action]
        if result is not None:
            rows = [r for r in rows if r["result"] == result]
        return rows

    def failed_operations(self, *, object_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """失败动作清单（错误码/操作人/时间齐备，可复核）。"""
        return self.operations(object_id=object_id, result="失败", limit=limit)

    # -- 合并视图与自检 -----------------------------------------------------

    def audit_trail(self, fact_id: str) -> Dict[str, Any]:
        """一条事实的完整审计轨迹：被谁引用过 + 相关操作账。"""
        return {
            "fact_id": fact_id,
            "citations": [c.to_dict() for c in self.who_cited(fact_id)],
            "operations": self.operations(object_id=fact_id),
        }

    def verify_append_only(self) -> Dict[str, Any]:
        """只增不改自检：两张审计表的四个触发器（UPDATE/DELETE 拒绝）都在。

        审计证据不可篡改是这条纪律的存在意义，故做成可复核的自检而非口头承诺。
        真实拒绝行为由 ``tests/test_audit_ledger.py::test_audit_tables_are_append_only``
        对实际行断言（行触发器需 ≥1 行受影响才触发，故自检以触发器存在性为准）。
        """
        connection = self.store.connect()
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'",
        ).fetchall()
        existing = {row["name"] for row in rows}
        expected = (
            "trg_retrievals_no_update", "trg_retrievals_no_delete",
            "trg_writeback_ops_no_update", "trg_writeback_ops_no_delete",
        )
        return {
            name: ("在" if name in existing else "缺失！")
            for name in expected
        }

    @staticmethod
    def _hit_attr(hit: Any, name: str) -> Any:
        """从命中对象取属性（dataclass 字段或 dict 键都认）。"""
        if isinstance(hit, Mapping):
            return hit.get(name)
        return getattr(hit, name, None)