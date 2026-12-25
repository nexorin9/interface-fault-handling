"""检索召回基线对拍（任务 41）：BM25-only vs BM25+实体 vs 三路融合。

三路融合到底比词法检索强多少，必须用同一批查询实测，不能只写「更准」。
若三路融合不优于 BM25-only，如实记录并说明原因，不调整口径掩盖。

口径：

- **先例集**：金标准夹具（tests/gold/cases.jsonl）里全部历史处置先例
  （去重后约 30 条），落临时证据库并重建 FTS5 索引；
- **查询集**：固定 30 条真实形状查询（来自金标准历史问题的改写），覆盖
  精确码 / 同义表述 / 跨接口 / 泛化描述四类；每条查询带人工标注的期望命中
  口径（标准化码集合 / 接口码集合 / 文案关键词）；
- **三种配置**（同一先例集、同一查询集）：
  1. ``bm25-only``：FTS5 归一分排序；
  2. ``bm25+entity``：FTS5 归一分 + 实体加权（接口码命中，上限 0.5）；
  3. ``fusion``：三路融合公式 ``min((semantic+bm25+entity)/2.5, 1.0)``，
     语义通道用 local_tf 确定性词袋余弦替身（嵌入端点本轮未实连，
     报告如实标注）；
- **指标**：top-5 命中率、首中平均名次、MRR（平均倒数排名）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ifh.engine.entity_link import ENTITY_BOOST_CAP, entity_boost, link_fact_entities
from ifh.engine.normalize import normalize_error_code
from ifh.engine.semantic import SemanticScorer
from ifh.engine.tokenize import tokenize_for_fts
from ifh.storage.store import EvidenceStore

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent
GOLD_PATH = PROJECT_ROOT / "tests" / "gold" / "cases.jsonl"

TOP_K = 5

CONFIG_BM25 = "bm25-only"
CONFIG_BM25_ENTITY = "bm25+entity"
CONFIG_FUSION = "three-way-fusion"
CONFIGURATIONS: Tuple[str, ...] = (CONFIG_BM25, CONFIG_BM25_ENTITY, CONFIG_FUSION)

CONFIG_LABELS: Dict[str, str] = {
    CONFIG_BM25: "BM25-only（FTS5 归一分）",
    CONFIG_BM25_ENTITY: "BM25 + 实体（接口码命中加权，上限 0.5）",
    CONFIG_FUSION: "三路融合（语义 local_tf 替身 + BM25 + 实体，/2.5）",
}

#: 期望口径：codes=标准化码集合；interfaces=接口码集合；text_any=命中事实
#: 文案/摘要/根因里须出现的关键词。泛化描述类查询用 codes=ALL_KNOWN_CODES
#: （宽松口径：度量「返回已知故障而非噪声」，报告如实标注口径差异）。
ALL_KNOWN_CODES = (
    "CONN_TIMEOUT", "DEADLOCK", "INVALID_CREDENTIAL", "SESSION_LIMIT_EXCEEDED",
    "LOCK_WAIT_TIMEOUT", "FIELD_MISSING", "BAD_GATEWAY", "GATEWAY_TIMEOUT",
    "CONN_POOL_EXHAUSTED",
)


@dataclass(frozen=True)
class QuerySpec:
    query_id: str
    query_type: str
    text: str
    codes: Tuple[str, ...] = ()
    interfaces: Tuple[str, ...] = ()
    text_any: Tuple[str, ...] = ()


QUERIES: Tuple[QuerySpec, ...] = (
    # —— 精确码（6）——
    QuerySpec("Q01", "精确码", "ORA-12154", codes=("CONN_TIMEOUT",)),
    QuerySpec("Q02", "精确码", "ORA-01017 invalid username/password", codes=("INVALID_CREDENTIAL",)),
    QuerySpec("Q03", "精确码", "HTTP_502", codes=("BAD_GATEWAY",)),
    QuerySpec("Q04", "精确码", "ORA-00020", codes=("SESSION_LIMIT_EXCEEDED",)),
    QuerySpec("Q05", "精确码", "LW-TIMEOUT 锁等待", codes=("LOCK_WAIT_TIMEOUT",)),
    QuerySpec("Q06", "精确码", "MED-SESS-FULL", codes=("SESSION_LIMIT_EXCEEDED",)),
    # —— 同义表述（9）——
    QuerySpec("Q07", "同义表述", "数据库连接超时", codes=("CONN_TIMEOUT",)),
    QuerySpec("Q08", "同义表述", "接口连不上数据库了", codes=("CONN_TIMEOUT", "SESSION_LIMIT_EXCEEDED")),
    QuerySpec("Q09", "同义表述", "连接池满了", codes=("CONN_POOL_EXHAUSTED",)),
    QuerySpec("Q10", "同义表述", "没有空闲连接可用", codes=("CONN_POOL_EXHAUSTED",)),
    QuerySpec("Q11", "同义表述", "事务被锁住超时了", codes=("LOCK_WAIT_TIMEOUT", "DEADLOCK")),
    QuerySpec("Q12", "同义表述", "会话数太多连不上了", codes=("SESSION_LIMIT_EXCEEDED",)),
    QuerySpec("Q13", "同义表述", "密码不对认证不过", codes=("INVALID_CREDENTIAL",)),
    QuerySpec("Q14", "同义表述", "报文里缺了必填的字段", codes=("FIELD_MISSING",)),
    QuerySpec("Q15", "同义表述", "网关返回了504", codes=("GATEWAY_TIMEOUT",)),
    # —— 跨接口（6）——
    QuerySpec("Q16", "跨接口", "LIS 报告查询超时", interfaces=("LIS-REPORT-QUERY",)),
    QuerySpec("Q17", "跨接口", "EMR 病历提交网关报错", interfaces=("EMR-DOC-SUBMIT",)),
    QuerySpec("Q18", "跨接口", "RIS 影像上传连不上", interfaces=("RIS-IMAGE-UPLOAD",)),
    QuerySpec("Q19", "跨接口", "医保结算上传会话上限", interfaces=("MED-SETTLE-UPLOAD",)),
    QuerySpec("Q20", "跨接口", "预约挂号网关超时", interfaces=("APPT-BOOK",)),
    QuerySpec("Q21", "跨接口", "订单提交和报告查询都超时",
              interfaces=("HIS-ORDER-SUBMIT", "LIS-REPORT-QUERY")),
    # —— 泛化描述（9，宽松口径：返回已知故障即命中）——
    QuerySpec("Q22", "泛化描述", "接口一直报错", codes=ALL_KNOWN_CODES),
    QuerySpec("Q23", "泛化描述", "系统很慢总是超时", codes=("CONN_TIMEOUT", "GATEWAY_TIMEOUT", "LOCK_WAIT_TIMEOUT")),
    QuerySpec("Q24", "泛化描述", "账号认证出问题了", codes=("INVALID_CREDENTIAL",)),
    QuerySpec("Q25", "泛化描述", "报文校验不过", codes=("FIELD_MISSING",)),
    QuerySpec("Q26", "泛化描述", "网关返回了错误", codes=("BAD_GATEWAY", "GATEWAY_TIMEOUT")),
    QuerySpec("Q27", "泛化描述", "连接建立不起来", codes=("CONN_TIMEOUT", "CONN_POOL_EXHAUSTED", "SESSION_LIMIT_EXCEEDED")),
    QuerySpec("Q28", "泛化描述", "服务不可用了", codes=ALL_KNOWN_CODES),
    QuerySpec("Q29", "泛化描述", "接口不稳定有报错", codes=ALL_KNOWN_CODES),
    QuerySpec("Q30", "泛化描述", "错误日志里全是超时", codes=("CONN_TIMEOUT", "GATEWAY_TIMEOUT", "LOCK_WAIT_TIMEOUT")),
)


@dataclass
class CorpusFact:
    """先例集里的一条历史处置事实。"""

    fact_id: str
    interface_code: str
    raw_error_code: str
    normalized_error_code: str
    error_text: str
    root_cause: str
    source_ref: str
    source_line: int
    event_time: str
    payload_digest: str = ""
    payload_shape: str = ""
    caller_system: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fact_id": self.fact_id, "interface_code": self.interface_code,
            "raw_error_code": self.raw_error_code,
            "normalized_error_code": self.normalized_error_code,
            "error_text": self.error_text, "root_cause": self.root_cause,
            "source_ref": self.source_ref, "source_line": self.source_line,
            "event_time": self.event_time, "payload_digest": self.payload_digest,
            "payload_shape": self.payload_shape, "caller_system": self.caller_system,
        }


def build_corpus(gold_path: Path = GOLD_PATH) -> List[CorpusFact]:
    """从金标准夹具收集全部历史先例（按 source_ref+event_time 去重）。"""
    cases = [json.loads(line) for line in gold_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    seen: Set[Tuple[str, str]] = set()
    corpus: List[CorpusFact] = []
    for case in cases:
        for prior in case.get("input", {}).get("priors", []):
            key = (str(prior.get("source_ref", "")), str(prior.get("event_time", "")))
            if key in seen:
                continue
            seen.add(key)
            raw = str(prior.get("raw_error_code", ""))
            text = str(prior.get("error_text", ""))
            normalized = normalize_error_code(raw, text)
            corpus.append(CorpusFact(
                fact_id=f"prior-{len(corpus) + 1:03d}",
                interface_code=str(prior.get("interface_code", "")),
                raw_error_code=raw,
                normalized_error_code=normalized.normalized_error_code,
                error_text=text,
                root_cause=str(prior.get("root_cause", "")),
                source_ref=str(prior.get("source_ref", "")),
                source_line=int(prior.get("source_line", 0)),
                event_time=str(prior.get("event_time", "")),
                payload_digest=str(prior.get("payload_digest", "")),
                payload_shape=str(prior.get("payload_shape", "")),
                caller_system=str(prior.get("caller_system", "")),
            ))
    return corpus


def _build_store(corpus: Sequence[CorpusFact], tmp_dir: Path) -> EvidenceStore:
    """先例集落临时证据库 + 重建 FTS5 索引（真 BM25 通道）。"""
    store = EvidenceStore(tmp_dir / "recall_baseline.db")
    store.migrate()
    for fact in corpus:
        store.connect().execute(
            """
            INSERT OR IGNORE INTO fault_facts (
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
            {
                **fact.to_dict(),
                "ingest_time": fact.event_time,
                "batch_date": fact.event_time[:10],
                "source_kind": "gold_prior",
                "parse_status": "可解析",
                "normalize_status": "精确命中",
                "fault_kind": "",
                "state": "被复用",
                "created_at": fact.event_time,
                "summary": fact.root_cause,
                "handled_by": "E-EXAMPLE",
                "receipt_id": "",
                "card_eligible": 1,
                "corrected_from_fact_id": "",
                "is_correction": 0,
            },
        )
    store.connect().commit()
    store.rebuild_fts()
    return store


def _channels_for_query(
    store: EvidenceStore,
    corpus: Sequence[CorpusFact],
    spec: QuerySpec,
    semantic_scorer: SemanticScorer,
) -> Dict[str, Dict[str, Any]]:
    """每条先例在三路上的通道分。"""
    fts_rows = {row["fact_id"]: row for row in store.fts_search(spec.text, limit=10_000)}
    query_entities = {"interface_code": ""}  # 泛化查询不带接口过滤；实体通道按事实自身接口与查询文本的接口词命中
    channels: Dict[str, Dict[str, Any]] = {}
    for fact in corpus:
        fts_norm = float(fts_rows.get(fact.fact_id, {}).get("normalized_score", 0.0))
        # 实体通道：查询文本里出现接口码 → 与事实接口一致则加权
        entity = 0.0
        if fact.interface_code and fact.interface_code in spec.text:
            entity = entity_boost({"interface_code": fact.interface_code},
                                  link_fact_entities(fact.to_dict())).boost
        semantic = semantic_scorer.score(spec.text, f"{fact.error_text} {fact.root_cause}")
        channels[fact.fact_id] = {"bm25": fts_norm, "entity": entity, "semantic": semantic}
    return channels


def _rank_scores(configuration: str, channels: Mapping[str, Mapping[str, Optional[float]]]) -> Dict[str, float]:
    """按配置计算排序分。"""
    scores: Dict[str, float] = {}
    for fact_id, channel in channels.items():
        bm25 = float(channel.get("bm25") or 0.0)
        entity = float(channel.get("entity") or 0.0)
        semantic = channel.get("semantic")
        if configuration == CONFIG_BM25:
            scores[fact_id] = bm25
        elif configuration == CONFIG_BM25_ENTITY:
            scores[fact_id] = bm25 + entity
        else:
            if semantic is None:
                scores[fact_id] = min((bm25 + entity) / (1.0 + ENTITY_BOOST_CAP), 1.0)
            else:
                scores[fact_id] = min((float(semantic) + bm25 + entity) / 2.5, 1.0)
    return scores


def _matches_expectation(fact: CorpusFact, spec: QuerySpec) -> bool:
    if spec.codes and fact.normalized_error_code not in spec.codes:
        return False
    if spec.interfaces and fact.interface_code not in spec.interfaces:
        return False
    if spec.text_any:
        haystack = f"{fact.error_text} {fact.root_cause}"
        if not any(keyword in haystack for keyword in spec.text_any):
            return False
    return bool(spec.codes or spec.interfaces or spec.text_any)


@dataclass
class ConfigMetrics:
    configuration: str
    hit_rate: float = 0.0
    avg_rank_of_first_hit: float = 0.0
    mrr: float = 0.0
    hits: int = 0
    per_query: List[Dict[str, Any]] = field(default_factory=list)


def run_baseline(corpus: Optional[Sequence[CorpusFact]] = None, *, tmp_dir: Optional[Path] = None,
                 queries: Sequence[QuerySpec] = QUERIES) -> Dict[str, ConfigMetrics]:
    """跑三种配置的召回对拍，返回 {configuration: ConfigMetrics}。"""
    import tempfile

    corpus = list(corpus) if corpus is not None else build_corpus()
    temp_context = tempfile.TemporaryDirectory() if tmp_dir is None else None
    work_dir = Path(tmp_dir) if tmp_dir is not None else Path(temp_context.name)
    try:
        store = _build_store(corpus, work_dir)
        semantic_scorer = SemanticScorer()  # local_tf 确定性替身（嵌入端点未实连，报告标注）
        results: Dict[str, ConfigMetrics] = {}
        for configuration in CONFIGURATIONS:
            metrics = ConfigMetrics(configuration=configuration)
            hit_count = 0
            ranks: List[int] = []
            reciprocal_ranks: List[float] = []
            for spec in queries:
                channels = _channels_for_query(store, corpus, spec, semantic_scorer)
                scores = _rank_scores(configuration, channels)
                # 排序口径：分降序 → fact_id 升序（稳定、可复现）
                ranked = sorted(corpus, key=lambda f: (-scores.get(f.fact_id, 0.0), f.fact_id))
                top = ranked[:TOP_K]
                first_rank: Optional[int] = None
                for rank, fact in enumerate(top, start=1):
                    if _matches_expectation(fact, spec):
                        first_rank = rank
                        break
                if first_rank is not None:
                    hit_count += 1
                    ranks.append(first_rank)
                    reciprocal_ranks.append(1.0 / first_rank)
                metrics.per_query.append({
                    "query_id": spec.query_id,
                    "type": spec.query_type,
                    "query": spec.text,
                    "hit": first_rank is not None,
                    "first_hit_rank": first_rank,
                    "top_fact_ids": [f.fact_id for f in top],
                })
            metrics.hits = hit_count
            metrics.hit_rate = round(hit_count / len(queries), 4)
            metrics.avg_rank_of_first_hit = round(sum(ranks) / len(ranks), 4) if ranks else 0.0
            metrics.mrr = round(sum(reciprocal_ranks) / len(reciprocal_ranks), 4) if reciprocal_ranks else 0.0
            results[configuration] = metrics
        store.close()
        return results
    finally:
        if temp_context is not None:
            temp_context.cleanup()


def write_recall_report(results: Mapping[str, ConfigMetrics], out_path: Path,
                        corpus_size: int) -> Path:
    """落 reports/recall-baseline.md：三种配置的命中率与平均名次对比。"""
    lines: List[str] = [
        "# 检索召回基线对拍报告",
        "",
        f"> 先例集：金标准夹具历史先例 {corpus_size} 条 ｜ 查询集：固定 {len(QUERIES)} 条"
        "（精确码/同义表述/跨接口/泛化描述四类）｜ top-k = 5",
        "> 语义通道说明：嵌入端点本轮未实连，三路融合配置的语义分用 local_tf 确定性"
        "词袋余弦替身计算——这是降级演示口径，不是最终对接方式；实连嵌入端点后须重跑本对拍。",
        "",
        "| 配置 | 命中率 | 首中平均名次 | MRR | 命中数 |",
        "|---|---|---|---|---|",
    ]
    for configuration in CONFIGURATIONS:
        metrics = results[configuration]
        lines.append(
            f"| `{configuration}` {CONFIG_LABELS[configuration]} | {metrics.hit_rate:.2%} | "
            f"{metrics.avg_rank_of_first_hit} | {metrics.mrr} | {metrics.hits}/{len(QUERIES)} |",
        )
    lines += [
        "",
        "## 逐查询明细",
        "",
        "| 查询 | 类型 | bm25-only | bm25+entity | 三路融合 |",
        "|---|---|---|---|---|",
    ]
    by_id = {configuration: {row["query_id"]: row for row in results[configuration].per_query}
             for configuration in CONFIGURATIONS}
    for spec in QUERIES:
        cells = []
        for configuration in CONFIGURATIONS:
            row = by_id[configuration][spec.query_id]
            mark = f"#{row['first_hit_rank']}" if row["hit"] else "未中"
            cells.append(mark)
        lines.append(f"| {spec.query_id} {spec.text} | {spec.query_type} | " + " | ".join(cells) + " |")

    # 如实结论：融合是否优于 BM25-only
    fusion = results[CONFIG_FUSION]
    bm25 = results[CONFIG_BM25]
    lines += ["", "## 结论（如实记录，不调整口径掩盖）", ""]
    if fusion.hit_rate > bm25.hit_rate:
        lines.append(
            f"- 三路融合命中率 {fusion.hit_rate:.2%} 优于 BM25-only {bm25.hit_rate:.2%}"
            f"（MRR {fusion.mrr} vs {bm25.mrr}）：实体加权与语义替身对同义表述/跨接口类查询有增量。",
        )
    elif fusion.hit_rate == bm25.hit_rate:
        lines.append(
            f"- 三路融合命中率 {fusion.hit_rate:.2%} 与 BM25-only {bm25.hit_rate:.2%} 持平："
            "本轮语义通道为 local_tf 替身（嵌入端点未实连），增量未体现；"
            "实连嵌入端点后须重跑对拍再下结论。",
        )
    else:
        lines.append(
            f"- 三路融合命中率 {fusion.hit_rate:.2%} **不优于** BM25-only {bm25.hit_rate:.2%}："
            "local_tf 语义替身给部分查询引入噪声分，把词法未命中的事实拉进 top-5 挤出真正命中。"
            "如实记录此差异；实连嵌入端点（真实语义分）后重跑，若仍不优则检查融合权重登记。",
        )
    weak = [spec.query_id for spec in QUERIES
            if not by_id[CONFIG_BM25][spec.query_id]["hit"]]
    if weak:
        lines.append(f"- BM25-only 未命中的查询：{'、'.join(weak)}（多为泛化描述类，宽松口径下仍可能不中）。")
    lines.append("")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path