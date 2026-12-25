"""压力集与冷启动数据可重复生成器（任务 43 压力集；任务 56 冷启动样例）。

真实院内数据本轮不可得，压力集必须**脚本化生成、可重跑、断网降级**：

- 固定随机种子：同 seed 重跑得到逐字节相同的输出（sha256 可核对）；
- 参数化：条数 / 接口码基数 / 根因分布 / 乱码率 / 重复率；
- 生成过程不依赖任何网络与外部数据集（纯本地伪随机），离线可跑；
- 产出标注「重生成即隔离」：压力集只做性能与鲁棒性，**不参与精度判定**
  （精度判定只用 tests/gold/）。
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: 根因分布：标准化码 → (权重, 文案模板池, 接口族)。
#: 文案模板为脱敏代表性样例（院内接口目录样式 + <EXAMPLE> 占位，不含真实标识）。
ROOT_CAUSE_PROFILES: Tuple[Tuple[str, float, Tuple[str, ...]], ...] = (
    ("CONN_TIMEOUT", 0.22, (
        "调用 {iface} 接口时数据库连接超时，等待 30 秒后仍未获得连接",
        "{iface} 接口连接池耗尽，无空闲连接可用",
        "中间件日志提示 TNS-12535 握手失败，{iface} 连不上数据库",
    )),
    ("FIELD_MISSING", 0.14, (
        "{iface} 回传报文缺少必填字段，校验失败无法入库",
        "{iface} 报文校验未过：模板版本不匹配，缺字段",
    )),
    ("BAD_GATEWAY", 0.12, (
        "{iface} 网关返回 502 Bad Gateway，上游服务无响应",
        "nginx upstream timed out，{iface} 网关超时",
    )),
    ("INVALID_CREDENTIAL", 0.10, (
        "{iface} 认证失败：用户名/口令无效，请核对口令轮换记录",
        "前置机返回 AUTH-401 凭据校验未过，{iface} 服务账号异常",
    )),
    ("CONN_POOL_EXHAUSTED", 0.10, (
        "{iface} 连接池耗尽，获取连接等待超时",
        "{iface} 上传服务无空闲连接，池内连接全部占用",
    )),
    ("LOCK_WAIT_TIMEOUT", 0.09, (
        "{iface} 事务锁等待超时，回滚后重试",
        "{iface} 批处理长事务占锁，写入等待超时",
    )),
    ("SESSION_LIMIT_EXCEEDED", 0.08, (
        "{iface} 会话数达到上限，最大连接数已占满",
        "前置机会话资源不足，{iface} 连接被拒",
    )),
    ("GATEWAY_TIMEOUT",  0.08, (
        "{iface} 网关等待上游响应超时（504）",
        "{iface} 上游排队系统无响应，网关超时",
    )),
    ("DEADLOCK", 0.07, (
        "{iface} 事务死锁（ORA-01581），系统已自动回滚",
        "{iface} 库存扣减与计费并发更新死锁",
    )),
)

#: 接口码基数（压力集用院内目录样式占位，不含真实系统标识）。
def _interface_codes(base: int) -> List[str]:
    prefixes = ("HIS-ORDER", "LIS-REPORT", "EMR-DOC", "RIS-IMAGE", "MED-SETTLE",
                "APPT-BOOK", "NRMS-NEWS", "PACS-STUDY", "HRP-FIN", "SCI-RES",
                "CLIN-PATH", "QA-AUDIT")
    return [f"{prefixes[i % len(prefixes)]}-SUBMIT-{i + 1:04d}" for i in range(base)]


#: 乱码行字节池（既非 UTF-8 也非 GB18030，鲁棒性压测用）。
_GARBAGE_BYTES = (b"\x80\x81\x82\xff\xfe", b"\xff\xfe\x89\x20", b"\xc3\x28\xa0\xa1")


@dataclass
class StressGenerationStats:
    rows: int
    seed: int
    interfaces: int
    garbage_rows: int
    duplicate_rows: int
    sha256_jsonl: str
    sha256_csv: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rows": self.rows, "seed": self.seed, "interfaces": self.interfaces,
            "garbage_rows": self.garbage_rows, "duplicate_rows": self.duplicate_rows,
            "sha256_jsonl": self.sha256_jsonl, "sha256_csv": self.sha256_csv,
            "note": "压力集只做性能与鲁棒性，不参与精度判定（精度判定只用 tests/gold/）",
        }


def generate_stress_facts(
    *,
    rows: int = 100_000,
    seed: int = 42,
    interface_base: int = 12,
    garbage_rate: float = 0.002,
    duplicate_rate: float = 0.01,
) -> Tuple[List[Dict[str, Any]], StressGenerationStats]:
    """生成压力集事实（确定性：同 seed 同参数 → 逐字节相同）。

    返回 (事实字典列表, 生成统计)。事实含 FaultFact 全字段口径；乱码行
    ``parse_status=不可解析``（保留行不丢弃，压失败路径计数）；重复行与前行
    同摘要同刻（压去重路径）。
    """
    rng = random.Random(seed)
    interfaces = _interface_codes(interface_base)
    weights = [profile[1] for profile in ROOT_CAUSE_PROFILES]

    facts: List[Dict[str, Any]] = []
    garbage_count = 0
    duplicate_count = 0
    day = 0
    for index in range(rows):
        if index and index % 500 == 0:
            day += 1  # 每 500 条推进一天（双时间分布）
        code, templates = _pick_profile(rng, weights)
        iface = interfaces[rng.randrange(len(interfaces))]
        template = templates[rng.randrange(len(templates))]
        error_text = template.format(iface=iface)
        month = 1 + (day % 12)
        day_of_month = 1 + (day % 28)
        event_time = "2026-{:02d}-{:02d}T{:02d}:{:02d}:{:02d}+08:00".format(
            month, day_of_month, rng.randrange(6, 22), rng.randrange(60), rng.randrange(60),
        )
        digest_payload = json.dumps({"seq": index % 997, "iface": iface}, ensure_ascii=False)
        digest = hashlib.sha256(digest_payload.encode("utf-8")).hexdigest()[:16]

        is_garbage = rng.random() < garbage_rate
        fact: Dict[str, Any] = {
            "fact_id": f"stress-{index + 1:06d}",
            "event_time": event_time,
            "ingest_time": event_time,
            "interface_code": iface,
            "caller_system": "ESB",
            "raw_error_code": code if rng.random() < 0.7 else "",
            "normalized_error_code": code,
            "error_text": error_text,
            "payload_digest": digest,
            "payload_shape": "seq,iface",
            "source_ref": f"stress_batch_{day + 1:04d}.csv",
            "source_line": (index % 500) + 2,
            "batch_date": event_time[:10],
            "source_kind": "file_drop",
            "parse_status": "不可解析" if is_garbage else "可解析",
            "normalize_status": "精确命中",
            "fault_kind": "",
            "state": "采集",
            "created_at": event_time,
            "summary": error_text[:60],
            "handled_by": "",
            "receipt_id": "",
            "card_eligible": not is_garbage,
        }
        if is_garbage:
            garbage_count += 1
            fact["error_text"] = ""  # 乱码行无有效文案（行保留、标不可解析）
        facts.append(fact)

        # 重复行：与上一条同摘要同刻（压去重），不改变主统计行数口径
        if facts and rng.random() < duplicate_rate:
            duplicate_count += 1
            dup = dict(facts[-1])
            dup["fact_id"] = f"stress-{index + 1:06d}-dup"
            facts.append(dup)

    stats = StressGenerationStats(
        rows=rows, seed=seed, interfaces=len(interfaces),
        garbage_rows=garbage_count, duplicate_rows=duplicate_count,
        sha256_jsonl="", sha256_csv="",
    )
    return facts, stats


def _pick_profile(rng: random.Random, weights: Sequence[float]) -> Tuple[str, Tuple[str, ...]]:
    pick = rng.random() * sum(weights)
    cumulative = 0.0
    for (code, weight, templates), w in zip(ROOT_CAUSE_PROFILES, weights):
        cumulative += w
        if pick <= cumulative:
            return code, templates
    code, _weight, templates = ROOT_CAUSE_PROFILES[-1]
    return code, templates


def write_stress_files(
    facts: Sequence[Dict[str, Any]],
    out_dir: Path,
    *,
    write_csv: bool = True,
    stats: Optional[StressGenerationStats] = None,
) -> StressGenerationStats:
    """落盘压力集：``stress_facts.jsonl``（事实层口径）+ 可选 ``stress_sample.csv``
    （原始文件形态，压采集路径）。返回带 sha256 的统计（重跑可核对逐字节一致）。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / "stress_facts.jsonl"
    with jsonl_path.open("w", encoding="utf-8", newline="\n") as handle:
        for fact in facts:
            handle.write(json.dumps(fact, ensure_ascii=False, sort_keys=True) + "\n")

    stats_sha = hashlib.sha256(jsonl_path.read_bytes()).hexdigest()

    csv_sha = ""
    if write_csv:
        import csv as csv_module

        csv_path = out_dir / "stress_sample.csv"
        header = ["日志时间", "接口编码", "错误码", "错误描述", "请求报文", "批次号"]
        with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv_module.writer(handle, lineterminator="\r\n")
            writer.writerow(header)
            for fact in facts:
                if fact.get("parse_status") == "不可解析":
                    continue  # 乱码行不进 CSV 样例（它们压的是字节路径，见 jsonl）
                writer.writerow([
                    fact["event_time"], fact["interface_code"], fact["raw_error_code"],
                    fact["error_text"], json.dumps({"seq": 0}, ensure_ascii=False),
                    fact["batch_date"],
                ])
        csv_sha = hashlib.sha256(csv_path.read_bytes()).hexdigest()

    result = stats if stats is not None else StressGenerationStats(
        rows=len(facts), seed=0, interfaces=0, garbage_rows=0, duplicate_rows=0,
        sha256_jsonl="", sha256_csv="",
    )
    result.sha256_jsonl = stats_sha
    result.sha256_csv = csv_sha
    return result


def load_stress_facts(path: Path) -> List[Dict[str, Any]]:
    """读回压力集事实（jsonl）。"""
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]