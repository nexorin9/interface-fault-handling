"""处置依据卡组装。

依据卡是本产品给接口岗看的主交付物：每条结论必须能点回原始记录行（R1），
缺出处的结论一律剔除并计入「不可用结论数」，不悄悄少给一条。

无历史先例时显示「首次出现 · 无先例」，不套用旧结论（R2）。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from ifh.engine.retrieve import RetrievalHit, group_key, index_by_group
from ifh.models import EvidenceCard, EvidenceConclusion, FaultFact

_CST = timezone(timedelta(hours=8))

#: 结论正文截断长度：卡片上够读，又不把整段堆栈糊上来。
SUMMARY_LIMIT = 90


def _now() -> str:
    return datetime.now(_CST).isoformat()


def _card_id(interface_code: str, normalized_error_code: str) -> str:
    seed = f"{interface_code}|{normalized_error_code}"
    return "card-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


def _conclusion_text(fact: FaultFact, recurrence_count: int) -> str:
    head = fact.summary or fact.error_text
    head = " ".join(head.split())
    if len(head) > SUMMARY_LIMIT:
        head = head[:SUMMARY_LIMIT] + "…"
    return f"同类错误第 {recurrence_count} 次出现：{head}"


def build_evidence_cards(
    hits: Sequence[RetrievalHit],
    facts: Sequence[FaultFact],
    *,
    top_k: int = 5,
    generated_at: Optional[str] = None,
    degraded: bool = False,
) -> List[EvidenceCard]:
    """把命中结果组装成依据卡列表（每个归簇一张卡）。

    - 结论必须带 `(source_ref, source_line)`，否则剔除并计入 `unusable_conclusions`；
    - 复发次数按「同接口 + 同标准化错误码」统计全量事实，不只统计本次命中；
    - `degraded=True` 表示本次未走模型，只用了确定性匹配。
    """
    generated = generated_at or _now()
    grouped = index_by_group(facts)
    hits_by_group: Dict[str, List[RetrievalHit]] = {}
    for hit in hits:
        hits_by_group.setdefault(group_key(hit.fact), []).append(hit)

    cards: List[EvidenceCard] = []
    for key, group_hits in hits_by_group.items():
        head = group_hits[0].fact
        group_facts = grouped.get(key, [])
        recurrence = len(group_facts)
        times = sorted(f.event_time for f in group_facts if f.event_time)

        conclusions: List[EvidenceConclusion] = []
        unusable = 0
        for hit in group_hits[:top_k]:
            fact = hit.fact
            # R1：没有出处就没有依据。人工补录（source_kind=manual）以出处编号
            # （工单号 / 群消息编号 / 厂商邮件）为定位，行号不适用（source_line=0）；
            # 出处缺失（card_eligible=False）的补录一律不出卡，仅内部检索可见。
            manual_source = fact.source_kind == "manual"
            if not fact.card_eligible or not fact.source_ref or (
                not fact.source_line and not manual_source
            ):
                unusable += 1
                continue
            conclusions.append(
                EvidenceConclusion(
                    fact_id=fact.fact_id,
                    conclusion=_conclusion_text(fact, recurrence),
                    handled_by=fact.handled_by or "工号-待登记",
                    occurred_at=fact.event_time,
                    source_ref=fact.source_ref,
                    source_line=fact.source_line,
                    confidence=hit.score,
                    recurrence_count=recurrence,
                    receipt_id=fact.receipt_id,
                )
            )

        if recurrence > 1:
            summary = f"该接口该错误已复发 {recurrence} 次，最近一次 {times[-1] if times else '未知'}"
        else:
            summary = "该接口该错误首次出现，历史无同类先例"
        if degraded:
            summary += "（本次未用模型，只跑了确定性匹配）"

        cards.append(
            EvidenceCard(
                card_id=_card_id(head.interface_code, head.normalized_error_code),
                interface_code=head.interface_code,
                normalized_error_code=head.normalized_error_code,
                summary=summary,
                conclusions=conclusions,
                recurrence_count=recurrence,
                first_seen_at=times[0] if times else "",
                last_seen_at=times[-1] if times else "",
                degraded=degraded,
                generated_at=generated,
                unusable_conclusions=unusable,
            )
        )

    cards.sort(key=lambda c: (-c.recurrence_count, c.interface_code, c.normalized_error_code))
    return cards


def no_precedent_note() -> Dict[str, str]:
    """无历史先例时的固定文案（R2）：不套用旧结论。"""
    return {
        "summary": "首次出现 · 无先例",
        "detail": "历史事实库里没有同类先例，本卡不给结论；请按接口厂商文档处理并人工登记。",
    }


# ============================================================ 出处回指与台账导出（任务 40）

@dataclass
class SourceLookup:
    """一次出处回指的结果。"""

    found: bool
    source_ref: str
    source_line: int
    preview: str = ""
    resolved_path: str = ""
    failure_code: str = ""
    failure_message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "found": self.found,
            "source_ref": self.source_ref,
            "source_line": self.source_line,
            "preview": self.preview,
            "resolved_path": self.resolved_path,
            "failure_code": self.failure_code,
            "failure_message": self.failure_message,
        }


def resolve_source_file(source_ref: str, search_dirs: Sequence[Path]) -> Optional[Path]:
    """按 source_ref 在候选目录里定位源文件（目录投递/证据库同目录/项目根）。"""
    if not source_ref:
        return None
    candidate = Path(source_ref)
    if candidate.is_absolute():
        return candidate if candidate.is_file() else None
    for directory in search_dirs:
        path = Path(directory) / source_ref
        if path.is_file():
            return path
    return None


def lookup_source_line(
    source_ref: str,
    source_line: int,
    *,
    search_dirs: Sequence[Path],
    preview_chars: int = 160,
) -> SourceLookup:
    """点回原始记录：打开源文件跳到 source_line，给出该行预览（脱敏后）。

    失败路径（任务 42 细化）：文件不存在 / 行号越界各给稳定错误码；
    预览一律过脱敏（事实层与回指预览都不落患者可识别明细）。
    """
    from ifh.redaction import redact_text

    if not source_ref or not source_line or source_line < 1:
        return SourceLookup(
            found=False, source_ref=source_ref, source_line=source_line,
            failure_code="SOURCE_REF_MISSING",
            failure_message="出处缺失（source_ref/source_line 为空），不可回指",
        )
    path = resolve_source_file(source_ref, search_dirs)
    if path is None:
        return SourceLookup(
            found=False, source_ref=source_ref, source_line=source_line,
            failure_code="SOURCE_FILE_NOT_FOUND",
            failure_message=f"源文件不存在：{source_ref}",
        )
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return SourceLookup(
            found=False, source_ref=source_ref, source_line=source_line,
            resolved_path=str(path), failure_code="SOURCE_UNREADABLE",
            failure_message=f"源文件读取失败：{exc}",
        )
    # 按物理行定位（与采集层同口径：CRLF/LF 归一后切分）
    lines = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
    if source_line > len(lines):
        return SourceLookup(
            found=False, source_ref=source_ref, source_line=source_line,
            resolved_path=str(path), failure_code="SOURCE_LINE_OUT_OF_RANGE",
            failure_message=f"行号越界：源文件共 {len(lines)} 行，要回指第 {source_line} 行",
        )
    line_bytes = lines[source_line - 1]
    text, _encoding, decode_error = _decode_line(line_bytes)
    if decode_error:
        return SourceLookup(
            found=True, source_ref=source_ref, source_line=source_line,
            resolved_path=str(path), preview="",
            failure_code="ROW_UNDECODABLE",
            failure_message=f"该行编码无法识别（{decode_error}），预览不可用",
        )
    preview = redact_text(" ".join(text.split()))[:preview_chars]
    return SourceLookup(
        found=True, source_ref=source_ref, source_line=source_line,
        preview=preview, resolved_path=str(path),
    )


def _decode_line(raw: bytes) -> Tuple[str, str, str]:
    for encoding in ("utf-8", "gb18030"):
        try:
            return raw.decode(encoding), encoding, ""
        except UnicodeDecodeError:
            continue
    return "", "", "既非 UTF-8 也非 GB18030"


# 台账导出的列定义（逐条带出处列，可交科长复核）。
LEDGER_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("card_id", "依据卡号"),
    ("interface_code", "接口码"),
    ("normalized_error_code", "标准化错误码"),
    ("conclusion", "处置结论"),
    ("handled_by", "处置人工号"),
    ("occurred_at", "发生时间"),
    ("receipt_id", "回执号"),
    ("source_ref", "出处文件"),
    ("source_line", "出处行号"),
    ("confidence", "置信度"),
    ("recurrence_count", "复发次数"),
    ("card_summary", "卡片摘要"),
)


def ledger_rows(cards: Sequence[EvidenceCard]) -> List[Dict[str, Any]]:
    """依据卡 → 台账行（每条结论一行，带出处列）。"""
    rows: List[Dict[str, Any]] = []
    for card in cards:
        for conclusion in card.conclusions:
            rows.append({
                "card_id": card.card_id,
                "interface_code": card.interface_code,
                "normalized_error_code": card.normalized_error_code,
                "conclusion": conclusion.conclusion,
                "handled_by": conclusion.handled_by,
                "occurred_at": conclusion.occurred_at,
                "receipt_id": conclusion.receipt_id,
                "source_ref": conclusion.source_ref,
                "source_line": conclusion.source_line,
                "confidence": round(conclusion.confidence, 4),
                "recurrence_count": conclusion.recurrence_count,
                "card_summary": card.summary,
            })
    return rows


def write_csv_table(path: Path, header: Sequence[str], rows: Sequence[Sequence[Any]]) -> Path:
    """通用 CSV 表格写入器（UTF-8 BOM + CRLF，Excel 兼容）。

    台账导出（``export_ledger``）与故障簇表格导出（任务 49）共用同一写入器，
    口径一致：表头 + 数据行，空值写空串。
    """
    import csv
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(list(header))
    for row in rows:
        writer.writerow(list(row))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xef\xbb\xbf" + buffer.getvalue().encode("utf-8"))
    return path


def export_ledger(cards: Sequence[EvidenceCard], out_path: Path, *, fmt: str = "csv") -> Path:
    """台账导出：csv / xlsx 处置台账，逐条带出处列，可交科长复核。

    导出行数与卡片结论条数一致（test_evidence_card 守住）；内容过脱敏。
    """
    from ifh.redaction import redact_text

    rows = ledger_rows(cards)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if fmt == "csv":
        write_csv_table(
            out_path,
            [label for _key, label in LEDGER_COLUMNS],
            [
                [
                    redact_text(str(row[key])) if key in ("conclusion", "card_summary") else row[key]
                    for key, _label in LEDGER_COLUMNS
                ]
                for row in rows
            ],
        )
        return out_path

    if fmt == "xlsx":
        import openpyxl

        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "处置台账"
        sheet.append([label for _key, label in LEDGER_COLUMNS])
        for row in rows:
            sheet.append([
                redact_text(str(row[key])) if key in ("conclusion", "card_summary") else row[key]
                for key, _label in LEDGER_COLUMNS
            ])
        workbook.save(out_path)
        return out_path

    raise ValueError(f"不支持的台账格式：{fmt!r}（csv / xlsx）")


# ============================================================ 出处失效与归属歧义失败路径（任务 42）

def detect_attribution_ambiguity(facts: Sequence[FaultFact]) -> Dict[str, set]:
    """归属歧义检测：同一报文摘要命中多个接口码 → 该摘要归属不明。

    返回 {payload_digest: {interface_code, ...}}，只保留命中 ≥2 个接口码的摘要
    （摘要为空的不参与——空摘要本来就不允许合并，见实体绑定任务 29）。
    """
    digest_ifaces: Dict[str, set] = {}
    for fact in facts:
        digest = (fact.payload_digest or "").strip()
        interface = (fact.interface_code or "").strip()
        if digest and interface:
            digest_ifaces.setdefault(digest, set()).add(interface)
    return {digest: ifaces for digest, ifaces in digest_ifaces.items() if len(ifaces) >= 2}


def verify_source_content(lookup: SourceLookup, fact: FaultFact) -> Optional[Dict[str, Any]]:
    """内容校验：行号在但内容对不上（源文件被覆盖/清理后错位）→ CONTENT_CHANGED。

    校验口径：权威实体＝接口码+报文摘要——回指行里应能看到事实的**接口码**
    （事实无接口码时退而求错误码之一）；对不上说明该行已不是当初记录的那条，
    显式降级不装看不见。
    """
    if not lookup.found or lookup.failure_code:
        return None
    interface_code = (fact.interface_code or "").strip()
    if interface_code:
        expected_tokens = [interface_code]
    else:
        expected_tokens = [
            token for token in (fact.raw_error_code, fact.normalized_error_code)
            if token and token.strip()
        ]
    if not expected_tokens:
        return None
    if any(token in lookup.preview for token in expected_tokens):
        return None
    return {
        "fact_id": fact.fact_id,
        "failure_code": "CONTENT_CHANGED",
        "message": (
            f"出处行号存在但内容已变：第 {lookup.source_line} 行里找不到 "
            f"{'/'.join(expected_tokens)}（源文件可能被覆盖或清理）"
        ),
    }


def verify_card_sources(
    cards: Sequence[EvidenceCard],
    facts: Sequence[FaultFact],
    *,
    search_dirs: Sequence[Path],
) -> List[EvidenceCard]:
    """出处失效检测：逐条结论按 (source_ref, source_line) 校验可回指性。

    失效（文件不存在/行号越界/内容已变/不可解码）→ 卡片标「出处失效」+
    可核对的失效原因（source_issues），needs_human 置位；结论不悄悄消失，
    也不装成有效依据。
    """
    facts_by_id = {fact.fact_id: fact for fact in facts}
    verified: List[EvidenceCard] = []
    for card in cards:
        issues: List[Dict[str, Any]] = []
        for conclusion in card.conclusions:
            fact = facts_by_id.get(conclusion.fact_id)
            if fact is None:
                continue
            lookup = lookup_source_line(fact.source_ref, fact.source_line, search_dirs=search_dirs)
            if not lookup.found or lookup.failure_code:
                issues.append({
                    "fact_id": fact.fact_id,
                    "failure_code": lookup.failure_code or "SOURCE_FILE_NOT_FOUND",
                    "message": lookup.failure_message or f"源文件不存在：{fact.source_ref}",
                })
                continue
            content_issue = verify_source_content(lookup, fact)
            if content_issue:
                issues.append(content_issue)
        if issues:
            reasons = "；".join(dict.fromkeys(issue["message"] for issue in issues))
            verified.append(replace(
                card,
                source_issues=issues,
                needs_human=True,
                summary=f"出处失效：{reasons}（原摘要：{card.summary}）",
            ))
        else:
            verified.append(replace(card, source_issues=[]))
    return verified


def mark_attribution_pending(
    cards: Sequence[EvidenceCard],
    facts: Sequence[FaultFact],
) -> List[EvidenceCard]:
    """检索命中归属歧义事实时：卡片标「归属待裁定」，该条不参与自动归簇。

    歧义口径见 ``detect_attribution_ambiguity``（同一摘要命中多个接口码）。
    标了此旗标的卡片 needs_human 置位——自动归簇/写回路径必须跳过它，
    交人工裁定（权威实体＝接口码+报文摘要，摘要指向矛盾时不猜归属）。
    """
    ambiguous = detect_attribution_ambiguity(facts)
    facts_by_id = {fact.fact_id: fact for fact in facts}
    marked: List[EvidenceCard] = []
    for card in cards:
        pending_facts: List[str] = []
        new_conclusions: List[EvidenceConclusion] = []
        for conclusion in card.conclusions:
            fact = facts_by_id.get(conclusion.fact_id)
            if fact and (fact.payload_digest or "").strip() in ambiguous:
                pending_facts.append(conclusion.fact_id)
                new_conclusions.append(replace(
                    conclusion,
                    note=conclusion.note or "归属待裁定：同一报文摘要命中多个接口码，不参与自动归簇",
                ))
            else:
                new_conclusions.append(conclusion)
        if pending_facts:
            marked.append(replace(
                card,
                conclusions=new_conclusions,
                attribution_pending=True,
                needs_human=True,
                summary=f"归属待裁定（{'、'.join(pending_facts)}）：{card.summary}",
            ))
        else:
            marked.append(replace(card, conclusions=new_conclusions))
    return marked


def build_evidence_cards_safe(
    hits: Sequence[Any],
    facts: Sequence[FaultFact],
    *,
    search_dirs: Optional[Sequence[Path]] = None,
    top_k: int = 5,
    degraded: bool = False,
    generated_at: Optional[str] = None,
) -> List[EvidenceCard]:
    """依据卡主路径安全包装：组装 + 出处失效校验 + 归属歧义标注。

    ``search_dirs`` 提供时逐条结论校验出处可回指性（查得到但点不回去要显式
    降级）；归属歧义事实命中的卡片标「归属待裁定」且不参与自动归簇。
    """
    cards = build_evidence_cards(hits, facts, top_k=top_k,
                                 degraded=degraded, generated_at=generated_at)
    if search_dirs:
        cards = verify_card_sources(cards, facts, search_dirs=search_dirs)
    cards = mark_attribution_pending(cards, facts)
    return cards
