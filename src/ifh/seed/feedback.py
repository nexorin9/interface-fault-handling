"""负样本回流通道（人工推翻 → 金标准待复核队列）。

人工推翻的结论要能回到金标准，否则每一轮人工纠错都白费（spec.md §3 输出闭环）。
回流纪律：

- 回流样例**先进待复核队列**（``tests/gold/incoming/pending.jsonl``），
  **独立复核**（复核人 ≠ 推翻人）后才并入金标准集；
- 与初标的 gold 集**分开存放**（incoming/ 子目录），并入动作只追加、留台账
  （``incoming/ledger.jsonl`` 记录待复核 → 已入集/已驳回 的全部状态流转）；
- 回流**不直接改写 cases.jsonl**——队列提交、复核、并入是三个独立动作，
  每个动作都可单独审计；
- 并入后的样例带完整金标准字段（is_negative=True、来源标注回流通道与复核人）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ifh.engine.override import OverrideRecord, override_stats
from ifh.redaction import is_valid_staff_id, redact_text

_CST = timezone(timedelta(hours=8))

#: 回流样例的期望判定词表映射：推翻理由类别 → 金标准 expected_verdict。
#: 回流样例一律是负样本（「应为否」）：记录内核不该做而人纠正了的行为。
FEEDBACK_VERDICT_MAP: Dict[str, str] = {
    "错误归并": "拆分-不同根因",      # 不该并的被并了 → 应拆分
    "错误拆分": "拆分-不同根因",      # 该并的被拆开了 → 同样标拆分待复核（并入时人工定簇）
    "无关": "拒绝-非故障",            # 误报 → 应拒绝
    "根因描述不准": "冲突-口径不一致",  # 归簇对但根因不准 → 口径冲突待人工
}


class ReviewStatus(str, Enum):
    """入集前的人工复核状态流转：待复核 → 已入集 / 已驳回。"""

    PENDING = "待复核"
    ACCEPTED = "已入集"
    REJECTED = "已驳回"
    MERGED = "已并入金标准"


@dataclass(frozen=True)
class FeedbackCase:
    """一条回流样例（金标准待复核队列的条目）。"""

    case_id: str
    input_summary: str
    expected_verdict: str
    reason_category: str
    source: str
    overridden_by: str
    created_at: str
    review_status: str = ReviewStatus.PENDING.value
    reviewed_by: str = ""
    reviewed_at: str = ""
    merged: bool = False

    def to_dict(self) -> Dict[str, Any]:
        data = dict(self.__dict__)
        data["review_status"] = self.review_status.value if isinstance(self.review_status, ReviewStatus) else self.review_status
        return data

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "FeedbackCase":
        return cls(
            case_id=str(payload["case_id"]),
            input_summary=str(payload.get("input_summary", "")),
            expected_verdict=str(payload.get("expected_verdict", "")),
            reason_category=str(payload.get("reason_category", "")),
            source=str(payload.get("source", "界面推翻")),
            overridden_by=str(payload.get("overridden_by", "")),
            created_at=str(payload.get("created_at", "")),
            review_status=str(payload.get("review_status", ReviewStatus.PENDING.value)),
            reviewed_by=str(payload.get("reviewed_by", "")),
            reviewed_at=str(payload.get("reviewed_at", "")),
            merged=bool(payload.get("merged", False)),
        )


class FeedbackError(ValueError):
    """回流契约违反：复核人即推翻人、状态非法流转等。"""


class NegativeFeedbackQueue:
    """人工推翻 → 金标准待复核队列 → 独立复核 → 并入金标准。"""

    def __init__(self, gold_root: Path) -> None:
        self.gold_root = Path(gold_root)
        self.incoming_dir = self.gold_root / "incoming"
        self.pending_path = self.incoming_dir / "pending.jsonl"
        self.ledger_path = self.incoming_dir / "ledger.jsonl"
        self.cases_path = self.gold_root / "cases.jsonl"

    # -- 提交 ---------------------------------------------------------------

    def submit_from_override(
        self,
        override: OverrideRecord,
        facts: Sequence[Mapping[str, Any]],
        *,
        at: Optional[str] = None,
    ) -> FeedbackCase:
        """把一条推翻/改判记录提交为待复核回流样例（不触碰 cases.jsonl）。"""
        created = at or datetime.now(_CST).isoformat()
        case_id = "FB-" + hashlib.sha256(
            f"{override.override_id}|{created}".encode("utf-8"),
        ).hexdigest()[:10]
        summary_parts = [redact_text(str(fact.get("summary") or fact.get("error_text") or ""))
                         for fact in facts]
        input_summary = "；".join(part for part in summary_parts if part)[:300]
        verdict = FEEDBACK_VERDICT_MAP.get(override.reason_category, "拆分-不同根因")
        case = FeedbackCase(
            case_id=case_id,
            input_summary=input_summary,
            expected_verdict=verdict,
            reason_category=override.reason_category,
            source="界面推翻",
            overridden_by=override.overridden_by,
            created_at=created,
            review_status=ReviewStatus.PENDING.value,
        )
        self._append_ledger(case, event="提交待复核")
        self._rewrite_pending(case, status=ReviewStatus.PENDING.value)
        return case

    # -- 复核 ---------------------------------------------------------------

    def review(self, case_id: str, *, accept: bool, reviewed_by: str,
               at: Optional[str] = None) -> FeedbackCase:
        """独立复核：待复核 → 已入集 / 已驳回。复核人 ≠ 推翻人（独立复核纪律）。"""
        if not is_valid_staff_id(reviewed_by):
            raise FeedbackError("复核人必须是工号占位（只落工号不落姓名）")
        case = self._find_case(case_id)
        if case.review_status != ReviewStatus.PENDING.value:
            raise FeedbackError(f"样例 {case_id} 当前状态为 {case.review_status}，只有待复核可复核")
        if reviewed_by.strip() == case.overridden_by.strip():
            raise FeedbackError("独立复核：复核人不得是推翻人本人")
        reviewed = at or datetime.now(_CST).isoformat()
        updated = FeedbackCase(
            **{**case.to_dict(),
               "review_status": (ReviewStatus.ACCEPTED if accept else ReviewStatus.REJECTED).value,
               "reviewed_by": reviewed_by.strip(),
               "reviewed_at": reviewed},
        )
        self._rewrite_pending(updated, status=updated.review_status)
        self._append_ledger(updated, event="已入集" if accept else "已驳回")
        return updated

    # -- 并入 ---------------------------------------------------------------

    def merge_accepted(self, *, at: Optional[str] = None) -> Dict[str, Any]:
        """把已入集的样例并入金标准 cases.jsonl（只追加）；返回并入前后统计。

        并入是独立动作：未复核（待复核/已驳回）的样例不并入；已并入的不重复并入。
        """
        merged_at = at or datetime.now(_CST).isoformat()
        cases = self._load_pending()
        existing = self._load_gold_cases()
        to_merge = [c for c in cases if c.review_status == ReviewStatus.ACCEPTED.value and not c.merged]

        before_total = len(existing)
        before_negative = sum(1 for c in existing if c.get("is_negative"))
        merged_rows: List[Dict[str, Any]] = []
        next_index = len([c for c in existing if str(c.get("case_id", "")).startswith("GOLD-FB-")]) + 1
        for case in to_merge:
            gold_case = {
                "case_id": f"GOLD-FB-{next_index:03d}",
                "input": {
                    "current": {"error_text": case.input_summary, "source": "回流样例摘要"},
                    "priors": [],
                },
                "expected_verdict": case.expected_verdict,
                "expected_basis": (
                    f"人工推翻回流：理由类别 {case.reason_category}；推翻人 {case.overridden_by}；"
                    f"复核人 {case.reviewed_by}（独立复核）；回流台账 {case.case_id}"
                ),
                "is_negative": True,
                "expected_cluster_id": "",
                "annotator": f"界面推翻回流 · {case.overridden_by} 推翻 · {case.reviewed_by} 复核入集",
                "source_ref": f"回流台账 {self.ledger_path.name}#{case.case_id}",
            }
            merged_rows.append(gold_case)
            next_index += 1

        if merged_rows:
            self.cases_path.parent.mkdir(parents=True, exist_ok=True)
            with self.cases_path.open("a", encoding="utf-8") as handle:
                for row in merged_rows:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")

        # 台账留痕：并入状态流转
        for case in to_merge:
            updated = FeedbackCase(**{**case.to_dict(), "review_status": ReviewStatus.MERGED.value,
                                      "merged": True})
            self._rewrite_pending(updated, status=updated.review_status)
            self._append_ledger(updated, event="已并入金标准")

        after_total = before_total + len(merged_rows)
        after_negative = before_negative + len(merged_rows)
        return {
            "merged_count": len(merged_rows),
            "total_before": before_total,
            "total_after": after_total,
            "negative_before": before_negative,
            "negative_after": after_negative,
            "negative_ratio_before": round(before_negative / before_total, 4) if before_total else 0.0,
            "negative_ratio_after": round(after_negative / after_total, 4) if after_total else 0.0,
            "merged_at": merged_at,
        }

    # -- 统计与查询 ---------------------------------------------------------

    def stats(self) -> Dict[str, Any]:
        cases = self._load_pending()
        by_status: Dict[str, int] = {}
        for case in cases:
            by_status[case.review_status] = by_status.get(case.review_status, 0) + 1
        return {
            "total": len(cases),
            "by_status": by_status,
            "by_reason": override_stats(
                [  # 用理由类别做统计口径（与推翻账一致）
                    _StubRecord(c.reason_category) for c in cases
                ],
            ) if cases else {},
        }

    def _find_case(self, case_id: str) -> FeedbackCase:
        for case in self._load_pending():
            if case.case_id == case_id:
                return case
        raise FeedbackError(f"回流样例 {case_id} 不在待复核队列")

    def _load_pending(self) -> List[FeedbackCase]:
        if not self.pending_path.is_file():
            return []
        rows = [json.loads(line) for line in self.pending_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [FeedbackCase.from_dict(row) for row in rows]

    def _load_gold_cases(self) -> List[Dict[str, Any]]:
        if not self.cases_path.is_file():
            return []
        return [json.loads(line) for line in self.cases_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _rewrite_pending(self, case: FeedbackCase, *, status: str) -> None:
        """待复核队列按 case_id 全量重写状态（队列文件小，台账才是只增真相源）。"""
        self.incoming_dir.mkdir(parents=True, exist_ok=True)
        cases = [c for c in self._load_pending() if c.case_id != case.case_id]
        cases.append(case)
        cases.sort(key=lambda c: c.created_at)
        with self.pending_path.open("w", encoding="utf-8") as handle:
            for item in cases:
                handle.write(json.dumps(item.to_dict(), ensure_ascii=False) + "\n")

    def _append_ledger(self, case: FeedbackCase, *, event: str) -> None:
        """回流台账只增不改：每次状态流转追加一行。"""
        self.incoming_dir.mkdir(parents=True, exist_ok=True)
        row = {**case.to_dict(), "ledger_event": event,
               "ledger_at": datetime.now(_CST).isoformat()}
        with self.ledger_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


class _StubRecord:
    """override_stats 需要 reason_category 属性；回流样例直接复用该统计口径。"""

    def __init__(self, reason_category: str) -> None:
        self.reason_category = reason_category