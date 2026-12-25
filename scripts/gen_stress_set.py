"""压力集与冷启动数据生成脚本（任务 43/56）。

用法::

    python scripts/gen_stress_set.py --rows 100000 --seed 42 [--out tests/stress]
    python scripts/gen_stress_set.py --cold-start 200 --seed 7 [--out tests/seed_samples]

- 压力集：固定种子可重跑，同 seed 重跑 sha256 相同；生成过程不发起任何网络请求
  （纯本地伪随机，断网降级）；产出标注「重生成即隔离，不参与精度判定」。
- 冷启动样例：3–6 个月历史工单形态（半结构化 + 列名变体 + 缺出处行），
  供任务 55 导入器压测。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from ifh.seed.stress_gen import generate_stress_facts, write_stress_files  # noqa: E402


def generate_cold_start_samples(rows: int, seed: int, out_dir: Path) -> dict:
    """冷启动历史工单样例（200 条默认）：xlsx/csv 混合、列名变体、缺出处行。"""
    import csv
    import random

    rng = random.Random(seed)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    iface_prefixes = ("HIS-ORDER", "LIS-REPORT", "EMR-DOC", "RIS-IMAGE", "MED-SETTLE", "APPT-BOOK")
    codes = ("ORA-12154", "ORA-01017", "HTTP_502", "ORA-00020", "LW-TIMEOUT", "")
    # 列名变体（现场导出工具三家写法）
    header_variants = (
        ["工单号", "接口编码", "错误码", "错误描述", "处理人", "完成时间", "出处"],
        ["ticket_no", "interface_code", "error_code", "error_msg", "handled_by", "done_at", "source"],
        ["工单编号", "接口", "返回码", "异常信息", "处理人工号", "处理时间", "出处编号"],
    )
    rows_out: list = []
    missing_source = 0
    for i in range(rows):
        header = header_variants[i % len(header_variants)]
        has_source = rng.random() > 0.05  # 5% 缺出处（导入器必须跳过并计数）
        if not has_source:
            missing_source += 1
        row = [
            f"TK-EXAMPLE-{i + 1:04d}",
            f"{iface_prefixes[i % len(iface_prefixes)]}-SUBMIT",
            codes[rng.randrange(len(codes))],
            f"接口报错样例 {i + 1}：连接超时或报文校验未过（脱敏代表性样例）",
            f"E{rng.randrange(1000, 9999)}",
            f"2026-{1 + (i % 6):02d}-{1 + (i % 28):02d}T10:00:00+08:00",
            f"TK-EXAMPLE-{i + 1:04d}" if has_source else "",
        ]
        rows_out.append((header, row))

    # 落两个文件：csv（第一种表头）+ xlsx（第二种表头），混合形态
    csv_path = out_dir / "cold_start_tickets.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\r\n")
        writer.writerow(rows_out[0][0])
        for _header, row in rows_out:
            writer.writerow(row)

    xlsx_path = out_dir / "cold_start_tickets.xlsx"
    try:
        import openpyxl

        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "历史工单"
        sheet.append(rows_out[1][0])  # 表头（第二种变体写法）
        for _header, row in rows_out:
            sheet.append(row)
        workbook.save(xlsx_path)
    except ImportError:
        xlsx_path = None

    stats = {
        "rows": rows,
        "seed": seed,
        "missing_source_rows": missing_source,
        "csv": str(csv_path),
        "xlsx": str(xlsx_path) if xlsx_path else "",
        "note": "冷启动样例为脱敏代表性样例（工单号/出处一律 TK-EXAMPLE 占位），不参与精度判定",
    }
    (out_dir / "cold_start_stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    return stats


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description="压力集与冷启动数据生成（固定种子可重跑）")
    parser.add_argument("--rows", type=int, default=100_000, help="压力集条数")
    parser.add_argument("--seed", type=int, default=42, help="随机种子")
    parser.add_argument("--out", default=str(PROJECT_ROOT / "tests" / "stress"), help="输出目录")
    parser.add_argument("--cold-start", type=int, default=0, help="冷启动样例条数（0 不生成）")
    parser.add_argument("--no-csv", action="store_true", help="压力集不落 CSV 样例")
    args = parser.parse_args(argv)

    raw_facts, stats = generate_stress_facts(rows=args.rows, seed=args.seed)
    written = write_stress_files(raw_facts, Path(args.out), write_csv=not args.no_csv, stats=stats)
    print(
        f"压力集 {written.rows:,} 条 → {Path(args.out) / 'stress_facts.jsonl'}\n"
        f"  sha256(jsonl)={written.sha256_jsonl[:16]}… sha256(csv)={written.sha256_csv[:16] or '（未落）'}…\n"
        f"  乱码行 {written.garbage_rows} · 重复行 {written.duplicate_rows} · 接口码基数 {written.interfaces}",
    )

    if args.cold_start:
        cold_stats = generate_cold_start_samples(
            args.cold_start, args.seed + 1, PROJECT_ROOT / "tests" / "seed_samples",
        )
        print(f"冷启动样例 {cold_stats['rows']} 条（缺出处 {cold_stats['missing_source_rows']}）→ tests/seed_samples/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())