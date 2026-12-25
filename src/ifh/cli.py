"""运维排障通道（CLI）。

桌面常驻小工具是主入口；CLI 只承担运维排障与批处理：

- `collect` —— 从投递目录读当日错误流水，产出带出处的故障事实；
- `search`  —— 检索历史处置先例，产出依据卡；
- `slice`   —— 一条命令复现上面两条并打印摘要行（竖切自检用）。

输出约定：`--json` 时 stdout 打印统一信封（status / command / duration_ms / count / data），
进度与告警走 stderr，方便脚本与排障两用。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ifh.adapters.file_drop import AdapterError, read_drop_file
from ifh.engine.normalize import fault_kind_for
from ifh.models import FaultFact

_CST = timezone(timedelta(hours=8))
PROJECT_ROOT = Path(__file__).resolve().parents[2]
FACTS_FILENAME = "fault_facts.jsonl"
FAILURES_FILENAME = "collect_failures.jsonl"
SUMMARY_FILENAME = "collect_summary.json"
CARDS_FILENAME = "evidence_cards.json"


def _now() -> str:
    return datetime.now(_CST).isoformat()


def _write_jsonl(path: Path, rows: Sequence[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_facts(path: Path) -> List[FaultFact]:
    if not path.exists():
        raise AdapterError("FACTS_NOT_FOUND", f"找不到事实文件：{path}（先跑 collect）")
    facts: List[FaultFact] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise AdapterError("FACTS_CORRUPT", f"事实文件第 {line_no} 行不是合法 JSON：{exc}") from exc
            facts.append(FaultFact(**payload))
    return facts


def _fact_id(index: int, payload_digest: str, source_ref: str, source_line: int) -> str:
    seed = f"{payload_digest}|{source_ref}|{source_line}"
    import hashlib

    return "fact-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


def collect(
    source: str,
    out_dir: str,
    *,
    interface_code: Optional[str] = None,
) -> Dict[str, Any]:
    """采集：读一份投递流水 → 落 `out/fault_facts.jsonl` + 失败清单 + 运行摘要。"""
    started = time.perf_counter()
    result = read_drop_file(source)

    facts: List[FaultFact] = []
    for index, event in enumerate(result.events, start=1):
        if interface_code and event.interface_code != interface_code:
            continue
        facts.append(
            FaultFact.from_event(
                _fact_id(index, event.payload_digest, event.source_ref, event.source_line),
                event,
                fault_kind=fault_kind_for(event.normalized_error_code),
                created_at=_now(),
                summary=event.error_text,
            )
        )

    out = Path(out_dir)
    _write_jsonl(out / FACTS_FILENAME, [f.to_dict() for f in facts])
    _write_jsonl(out / FAILURES_FILENAME, [f.to_dict() for f in result.failures])

    elapsed = time.perf_counter() - started
    summary = {
        "source_ref": result.source_ref,
        "collect_state": "已采到",
        "total_rows": result.total_rows,
        "collected": len(facts),
        "failures": result.failure_count,
        "duplicate_rows": result.duplicate_rows,
        "duration_s": round(elapsed, 3),
        "generated_at": _now(),
    }
    _write_json(out / SUMMARY_FILENAME, summary)
    return {"summary": summary, "facts": facts, "out_dir": str(out)}


def search(
    facts: Sequence[FaultFact],
    out_dir: str,
    *,
    interface_code: Optional[str] = None,
    normalized_error_code: Optional[str] = None,
    keyword: Optional[str] = None,
    batch_date: Optional[str] = None,
    top_k: int = 5,
    threshold: Optional[float] = None,
) -> Dict[str, Any]:
    """检索：按四过滤面找历史先例 → 三路打分接入 → 落 `out/evidence_cards.json`。"""
    from ifh.engine.retrieve import build_cards_from_query

    started = time.perf_counter()
    # 主路径（任务 10）：统一检索入口 + 依据卡组装。
    # 语义通道未配置时 degraded=True（模型不可达降级为确定性匹配的口径一致）。
    query_kwargs: Dict[str, Any] = dict(
        interface_code=interface_code,
        normalized_error_code=normalized_error_code,
        keyword=keyword,
        batch_date=batch_date,
        top_k=top_k,
    )
    if threshold is not None:
        query_kwargs["threshold"] = threshold
    hits, cards, query_summary = build_cards_from_query(facts, **query_kwargs)
    payload = {
        "generated_at": _now(),
        "query": {
            "interface_code": interface_code,
            "normalized_error_code": normalized_error_code,
            "keyword": keyword,
            "batch_date": batch_date,
            "top_k": top_k,
        },
        "hit_count": query_summary["hit_count"],
        "no_precedent": query_summary["no_precedent"],
        "no_precedent_note": query_summary["no_precedent_note"],
        "degraded": query_summary["degraded"],
        "channel_scores_sample": [hit.to_dict()["channel_scores"] for hit in hits[:3]],
        "cards": [card.to_dict() for card in cards],
    }
    out = Path(out_dir)
    _write_json(out / CARDS_FILENAME, payload)
    elapsed = time.perf_counter() - started
    return {"summary": payload, "cards": cards, "duration_s": round(elapsed, 3), "out_dir": str(out)}


def _print_line(text: str) -> None:
    print(text, flush=True)


def _envelope(command: str, duration_ms: int, count: int, data: Any) -> str:
    return json.dumps(
        {
            "status": "success",
            "command": command,
            "duration_ms": duration_ms,
            "count": count,
            "data": data,
        },
        ensure_ascii=False,
        indent=2,
    )


def _envelope_error(command: str, error: str, error_code: str = "") -> str:
    return json.dumps(
        {
            "status": "error",
            "command": command,
            "error": error,
            "error_code": error_code,
            "data": None,
        },
        ensure_ascii=False,
        indent=2,
    )


def cmd_collect(args: argparse.Namespace) -> int:
    try:
        result = collect(args.source, args.out, interface_code=args.interface)
    except AdapterError as exc:
        print(_envelope_error("collect", exc.message, exc.error_code), flush=True)
        return 2
    summary = result["summary"]
    if args.json:
        print(_envelope("collect", int(summary["duration_s"] * 1000), summary["collected"], summary), flush=True)
    else:
        _print_line(
            f"采集条数 {summary['collected']} · 失败行 {summary['failures']} · "
            f"去重 {summary['duplicate_rows']} · 耗时 {summary['duration_s']}s"
        )
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    facts_path = Path(args.facts)
    try:
        facts = _load_facts(facts_path)
        result = search(
            facts,
            args.out,
            interface_code=args.interface,
            normalized_error_code=args.error_code,
            keyword=args.keyword,
            batch_date=args.batch,
            top_k=args.top_k,
        )
    except AdapterError as exc:
        print(_envelope_error("search", exc.message, exc.error_code), flush=True)
        return 2
    payload = result["summary"]
    if args.json:
        print(_envelope("search", int(result["duration_s"] * 1000), payload["hit_count"], payload), flush=True)
    else:
        _print_line(
            f"命中先例 {payload['hit_count']} · 依据卡 {len(payload['cards'])} · "
            f"耗时 {result['duration_s']}s"
            + ("　→ 首次出现 · 无先例" if payload["no_precedent"] else "")
        )
    return 0


def cmd_slice(args: argparse.Namespace) -> int:
    """一条命令复现采集 + 检索，并打印一行摘要（竖切自检）。"""
    started = time.perf_counter()
    try:
        collected = collect(args.source, args.out, interface_code=args.interface)
        facts_path = Path(args.out) / FACTS_FILENAME
        facts = _load_facts(facts_path)
        searched = search(
            facts,
            args.out,
            interface_code=args.interface,
            keyword=args.keyword,
            top_k=args.top_k,
        )
    except AdapterError as exc:
        print(_envelope_error("slice", exc.message, exc.error_code), flush=True)
        return 2

    elapsed = time.perf_counter() - started
    summary = collected["summary"]
    payload = searched["summary"]
    line = (
        f"采集条数 {summary['collected']} · 失败行 {summary['failures']} · "
        f"去重 {summary['duplicate_rows']} · 命中先例 {payload['hit_count']} · "
        f"依据卡 {len(payload['cards'])} · 耗时 {elapsed:.2f}s"
        + ("　→ 首次出现 · 无先例" if payload["no_precedent"] else "")
    )
    if args.json:
        print(
            _envelope(
                "slice",
                int(elapsed * 1000),
                summary["collected"],
                {
                    "collect": summary,
                    "search": payload,
                    "summary_line": line,
                    "out_dir": args.out,
                },
            ),
            flush=True,
        )
    else:
        _print_line(line)
    return 0


def cmd_run_summary(args: argparse.Namespace) -> int:
    """运行摘要命令（任务 53）：本次运行各步骤条数/失败数/耗时。

    跑一遍 collect + search，按真实步骤计数与耗时组装 RunSummary 并渲染；
    失败动作经 StructuredLogger 落 round 根 logs/（不进项目子目录）。
    """
    from ifh.observability import RunSummary, StructuredLogger

    summary = RunSummary()
    logger = StructuredLogger(batch=args.out)

    # 步骤 1：采集
    t0 = time.perf_counter()
    try:
        collected = collect(args.source, args.out, interface_code=args.interface)
    except AdapterError as exc:
        logger.log_failure(exc.error_code, "cli.collect",
                           duration_ms=int((time.perf_counter() - t0) * 1000),
                           context={"source": str(args.source)})
        summary.add_step("collect", failures=1,
                         duration_ms=int((time.perf_counter() - t0) * 1000),
                         error_codes=[exc.error_code])
        print(summary.render(), flush=True)
        return 2
    collect_ms = int((time.perf_counter() - t0) * 1000)
    csum = collected["summary"]
    summary.add_step("collect", count=csum["collected"], failures=csum["failures"],
                     duration_ms=collect_ms,
                     error_codes=["ROW_UNDECODABLE"] if csum["failures"] else [])

    # 步骤 2：检索
    t1 = time.perf_counter()
    facts = _load_facts(Path(args.out) / FACTS_FILENAME)
    searched = search(facts, args.out, interface_code=args.interface,
                      keyword=args.keyword, top_k=args.top_k)
    search_ms = int((time.perf_counter() - t1) * 1000)
    psum = searched["summary"]
    summary.add_step("search", count=psum["hit_count"], failures=0, duration_ms=search_ms)

    logger.log_info("cli.run_summary", duration_ms=summary.total_duration_ms,
                    context={"total_count": summary.total_count,
                             "total_failures": summary.total_failures})

    if args.json:
        print(_envelope("run_summary", summary.total_duration_ms, summary.total_count,
                        summary.to_dict()), flush=True)
    else:
        print(summary.render(), flush=True)
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """凭据位检测 + 端到端自检（任务 16）：可用 / 缺失 / 无效 逐项报告。

    检测各凭据位（ITSM_BASE_URL / ITSM_TOKEN 环境变量、投递目录、oracledb），
    并跑一条 collect→search 端到端自检（用内置样例，不依赖外部系统）。
    写回凭据缺失不阻断 doctor（写回是人工确认后的可选路径）；核心采集/检索
    自检失败才返回非零。
    """
    import os

    checks: List[Dict[str, Any]] = []

    def _check(name: str, status: str, detail: str = "") -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    # 凭据位：ITSM（写回，可选）
    itsm_base = os.environ.get("ITSM_BASE_URL", "").strip()
    itsm_token = os.environ.get("ITSM_TOKEN", "").strip()
    _check("ITSM_BASE_URL", "可用" if itsm_base else "缺失",
           "写回出站基址（环境变量）" if itsm_base else "未配置：写回需人工确认后才用，缺失不阻断")
    _check("ITSM_TOKEN", "可用" if itsm_token else "缺失",
           "Bearer 令牌（环境变量，只读不落盘）" if itsm_token else "未配置")

    # 投递目录
    drop = Path(args.drop_dir)
    _check("投递目录", "可用" if drop.is_dir() else "缺失", str(drop))

    # oracledb（db_view 适配器，可选）
    try:
        import oracledb  # noqa: F401
        _check("oracledb", "可用", "DB 视图适配器依赖")
    except ImportError:
        _check("oracledb", "缺失", "未安装：db_view 适配器用延迟导入，本轮以文件投递为主")

    # 端到端自检：collect→search（内置样例）
    sample = PROJECT_ROOT / "tests" / "samples" / "drop_normal_8rows.csv"
    selfcheck = "跳过"
    if sample.exists():
        t0 = time.perf_counter()
        try:
            collected = collect(str(sample), args.out)
            facts = _load_facts(Path(args.out) / FACTS_FILENAME)
            # 带关键词检索，验证「命中先例」路径（而非只走无先例分支）
            searched = search(facts, args.out, keyword="连接超时", top_k=3)
            selfcheck = (
                f"采集 {collected['summary']['collected']} 条 · "
                f"命中先例 {searched['summary']['hit_count']} · "
                f"耗时 {(time.perf_counter() - t0):.2f}s"
            )
            _check("collect→search 自检", "可用", selfcheck)
        except AdapterError as exc:
            _check("collect→search 自检", "无效", f"{exc.error_code}: {exc.message}")
            selfcheck = "失败"
    else:
        _check("collect→search 自检", "缺失", f"找不到内置样例 {sample}")

    core_ok = all(c["status"] != "无效" for c in checks if "自检" in c["name"])
    payload = {"checks": checks, "core_ok": core_ok, "selfcheck": selfcheck}
    if args.json:
        print(_envelope("doctor", 0, len(checks), payload), flush=True)
    else:
        print("接口故障处置系统 · doctor 自检", flush=True)
        print("-" * 56, flush=True)
        for c in checks:
            # ASCII 状态标记（产品代码不用 emoji 作图标；状态词本身已承载含义）
            mark = {"可用": "[ok]", "缺失": "[--]", "无效": "[!!]"}.get(c["status"], "[?]")
            print(f"  {mark} {c['name']:<22} {c['status']}"
                  + (f" · {c['detail']}" if c["detail"] else ""), flush=True)
        print("-" * 56, flush=True)
        print(f"  端到端自检：{selfcheck}", flush=True)
    return 0 if core_ok else 2


def cmd_import(args: argparse.Namespace) -> int:
    """历史工单冷启动导入（任务 55/57）：工单导出 → 证据库 + 同步 jsonl。

    读 xlsx / csv 工单（容忍列名变体），缺出处行跳过并计数，按 payload_digest +
    source_ref 幂等去重；``--resume`` 走分片断点续跑（进度落 settings 表）。
    导入后把 manual 事实同步到 ``out/fault_facts.jsonl``，``search`` 即可检索到先例。
    """
    from ifh.seed.importer import TicketImporter
    from ifh.storage.store import EvidenceStore

    started = time.perf_counter()
    path = Path(args.file)
    if not path.exists():
        print(_envelope_error("import", f"工单文件不存在：{path}", "SOURCE_NOT_FOUND"), flush=True)
        return 2

    store = EvidenceStore(Path(args.out) / "evidence.db")
    store.migrate()
    importer = TicketImporter(store, batch_date=args.batch_date or _now()[:10])
    try:
        if args.resume:
            rep = importer.import_sharded(path, shard_size=args.shard_size)
        else:
            rep = importer.import_file(path)
    except Exception as exc:
        store.close()
        print(_envelope_error("import", f"导入失败：{exc}", "IMPORT_FAILED"), flush=True)
        return 2

    # 同步 manual 事实到 jsonl（search CLI 读这里）
    facts = store.fetch_facts(source_kind="manual")
    _write_jsonl(Path(args.out) / FACTS_FILENAME, [f.to_dict() for f in facts])
    store.close()

    if args.json:
        print(_envelope("import", int((time.perf_counter() - started) * 1000),
                        rep.imported, rep.to_dict()), flush=True)
    else:
        print(rep.render(), flush=True)
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    """处置台账导出（任务 40）：检索出依据卡 → csv / xlsx，逐行带出处列。

    台账每行带出处行号，可逐条点回原始记录；缺出处的结论不进台账（组装阶段已剔除），
    单列为「不可用结论数」。导出内容过脱敏。
    """
    from ifh.engine.evidence import export_ledger

    started = time.perf_counter()
    facts_path = Path(args.facts)
    if not facts_path.exists():
        print(_envelope_error("export", f"找不到事实文件：{facts_path}（先跑 collect 或 import）",
                              "FACTS_NOT_FOUND"), flush=True)
        return 2

    facts = _load_facts(facts_path)
    # 台账导出是「全量先例」视图：threshold=0 让全部事实成簇（不设相关门槛）
    searched = search(
        facts, args.out,
        interface_code=args.interface,
        normalized_error_code=args.error_code,
        keyword=args.keyword,
        batch_date=args.batch,
        top_k=args.top_k,
        threshold=0.0,
    )
    cards = searched["cards"]
    fmt = args.format
    out_path = Path(args.output) if args.output else Path(args.out) / f"处置台账.{fmt}"
    try:
        export_ledger(cards, out_path, fmt=fmt)
    except Exception as exc:
        print(_envelope_error("export", f"导出台账失败：{exc}", "EXPORT_FAILED"), flush=True)
        return 2

    elapsed = int((time.perf_counter() - started) * 1000)
    if args.json:
        print(_envelope("export", elapsed, len(cards),
                        {"out": str(out_path), "format": fmt, "cards": len(cards)}), flush=True)
    else:
        _print_line(
            f"台账导出 {len(cards)} 张依据卡 → {out_path}（{fmt}）· 耗时 {elapsed / 1000:.2f}s"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ifh.cli",
        description="接口故障处置系统 · 运维排障通道",
    )
    parser.add_argument("--json", action="store_true", help="stdout 输出统一 JSON 信封")
    sub = parser.add_subparsers(dest="command", required=True)

    p_collect = sub.add_parser("collect", help="从投递目录采集当日错误流水")
    p_collect.add_argument("--source", required=True, help="投递文件路径（CSV）")
    p_collect.add_argument("--out", default="out", help="产物目录，默认 out")
    p_collect.add_argument("--interface", default=None, help="只保留指定接口码")
    p_collect.set_defaults(func=cmd_collect)

    p_search = sub.add_parser("search", help="检索历史处置先例并出依据卡")
    p_search.add_argument("--facts", default=f"out/{FACTS_FILENAME}", help="事实文件路径")
    p_search.add_argument("--out", default="out", help="产物目录，默认 out")
    p_search.add_argument("--interface", default=None, help="过滤面：接口码")
    p_search.add_argument("--error-code", default=None, help="过滤面：标准化错误码")
    p_search.add_argument("--keyword", default=None, help="过滤面：关键词")
    p_search.add_argument("--batch", default=None, help="过滤面：批次日期")
    p_search.add_argument("--top-k", type=int, default=5, help="返回条数，默认 5")
    p_search.set_defaults(func=cmd_search)

    p_slice = sub.add_parser("slice", help="一条命令跑通采集 + 检索并打印摘要行")
    p_slice.add_argument("--source", required=True, help="投递文件路径（CSV）")
    p_slice.add_argument("--out", default="out", help="产物目录，默认 out")
    p_slice.add_argument("--interface", default=None, help="只保留并检索指定接口码")
    p_slice.add_argument("--keyword", default=None, help="检索关键词")
    p_slice.add_argument("--top-k", type=int, default=5, help="返回条数，默认 5")
    p_slice.set_defaults(func=cmd_slice)

    p_summary = sub.add_parser("run-summary", help="本次运行各步骤条数/失败数/耗时（运行摘要）")
    p_summary.add_argument("--source", required=True, help="投递文件路径（CSV）")
    p_summary.add_argument("--out", default="out", help="产物目录，默认 out")
    p_summary.add_argument("--interface", default=None, help="只保留指定接口码")
    p_summary.add_argument("--keyword", default=None, help="检索关键词")
    p_summary.add_argument("--top-k", type=int, default=5, help="返回条数，默认 5")
    p_summary.set_defaults(func=cmd_run_summary)

    p_doctor = sub.add_parser("doctor", help="凭据位检测（可用/缺失/无效）+ collect→search 端到端自检")
    p_doctor.add_argument("--out", default="out", help="自检产物目录，默认 out")
    p_doctor.add_argument("--drop-dir", default="drop", help="投递目录，默认 drop")
    p_doctor.set_defaults(func=cmd_doctor)

    p_import = sub.add_parser("import", help="历史工单冷启动导入（xlsx/csv，容忍列名变体，幂等去重）")
    p_import.add_argument("--file", required=True, help="工单导出文件路径（xlsx / csv）")
    p_import.add_argument("--out", default="out", help="产物目录（证据库 evidence.db + fault_facts.jsonl），默认 out")
    p_import.add_argument("--batch-date", default=None, help="批次日期，默认今天")
    p_import.add_argument("--resume", action="store_true", help="分片断点续跑（进度落 settings 表）")
    p_import.add_argument("--shard-size", type=int, default=50, help="续跑片大小，默认 50")
    p_import.set_defaults(func=cmd_import)

    p_export = sub.add_parser("export", help="处置台账导出（csv / xlsx，逐行带出处列，内容脱敏）")
    p_export.add_argument("--facts", default=f"out/{FACTS_FILENAME}", help="事实文件路径")
    p_export.add_argument("--out", default="out", help="产物目录，默认 out")
    p_export.add_argument("--format", choices=("csv", "xlsx"), default="csv", help="台账格式，默认 csv")
    p_export.add_argument("--output", default=None, help="台账输出路径，默认 out/处置台账.<format>")
    p_export.add_argument("--interface", default=None, help="过滤面：接口码")
    p_export.add_argument("--error-code", default=None, help="过滤面：标准化错误码")
    p_export.add_argument("--keyword", default=None, help="过滤面：关键词")
    p_export.add_argument("--batch", default=None, help="过滤面：批次日期")
    p_export.add_argument("--top-k", type=int, default=50, help="返回条数，默认 50")
    p_export.set_defaults(func=cmd_export)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
