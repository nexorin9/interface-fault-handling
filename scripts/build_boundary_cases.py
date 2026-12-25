"""构建边界用例集 tests/boundary/boundary_cases.jsonl（任务 28）。

七类脏输入各两条：只有文案没错误码 / 堆栈片段 / HTML 错误页 / 同一错误码不同根因 /
摘要缺失 / 多接口码命中 / 乱码行。边界集**只约束行为，不参与精度统计**——
与金标准集（tests/gold/）、压力集（tests/stress/）物理分开。

每条样例写清期望行为（应拒判 / 应拆分 / 应标归属歧义 / 应标不可解析 / 可清洗可回指），
不含具体厂商真实标识（接口码用本院目录样式、报文用 <EXAMPLE> 占位）。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BOUNDARY_DIR = PROJECT_ROOT / "tests" / "boundary"
OUT_PATH = BOUNDARY_DIR / "boundary_cases.jsonl"


def _digest(payload: str) -> str:
    if not payload:
        return ""
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


CASES: List[Dict[str, Any]] = []


def add(case_id: str, boundary: str, expected_behavior: str, check: str,
        payload: Dict[str, Any], note: str = "") -> None:
    CASES.append({
        "case_id": case_id,
        "boundary": boundary,
        "expected_behavior": expected_behavior,
        "check": check,
        "payload": payload,
        "note": note,
    })


# --- 1. 只有文案没错误码 ---------------------------------------------------
add("B-01a", "只有文案没错误码", "应派生并归簇", "kernel", {
    "current": {
        "event_time": "2026-12-15T08:00:00+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "raw_error_code": "",
        "error_text": "调用订单提交接口时数据库连接超时，等待 30 秒后仍未获得连接",
        "payload_digest": _digest('{"order_type":"OUTPATIENT"}'),
        "source_ref": "S-<EXAMPLE>-DROP",
        "source_line": 2,
    },
    "priors": [{
        "event_time": "2026-12-14T08:00:00+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "raw_error_code": "ORA-12154",
        "error_text": "数据库连接超时",
        "payload_digest": _digest('{"order_type":"OUTPATIENT"}'),
        "source_ref": "TK-EXAMPLE-0201",
        "source_line": 3,
        "root_cause": "防火墙白名单缺失",
        "cause_hint": "firewall",
        "handled_by": "E1001",
        "cluster_id": "CL-HISOS-CONN",
    }],
}, "缺错误码由文案派生 CONN_TIMEOUT，与先例同簇")

add("B-01b", "只有文案没错误码", "应拒判", "kernel", {
    "current": {
        "event_time": "2026-12-15T09:00:00+08:00",
        "interface_code": "RIS-IMAGE-UPLOAD",
        "raw_error_code": "",
        "error_text": "连接池耗尽，无法获取数据库连接",
        "payload_digest": _digest('{"study_id":"S-<EXAMPLE>"}'),
        "source_ref": "S-<EXAMPLE>-DROP",
        "source_line": 3,
    },
    "priors": [],
}, "派生成功但历史无先例 → 首次出现 · 无先例，拒绝套用旧结论（R2）")

# --- 2. 堆栈片段 -----------------------------------------------------------
add("B-02a", "堆栈片段", "可清洗可回指", "clean", {
    "text": (
        "java.sql.SQLException: ORA-00020: maximum number of processes exceeded\n"
        "\tat com.hospital.esb.OrderService.submit(OrderService.java:118)\n"
        "\tat java.base/java.util.concurrent.FutureTask.run(FutureTask.java:264)"
    ),
}, "堆栈清洗：异常类型行 + 首个应用帧（避开 JDK 帧）+ SQL 错误码，片段偏移可回指")

add("B-02b", "堆栈片段", "可清洗可回指", "clean", {
    "text": (
        "oracle.jdbc.OracleDatabaseException: ORA-12541: TNS:no listener\n"
        "\tat oracle.jdbc.driver.T2CCConnection.ping(T2CCConnection.java:1)\n"
        "\tat com.hospital.esb.HealthCheck.run(HealthCheck.java:9)"
    ),
}, "堆栈清洗：ORA-12541 被提取为 SQL 错误码，应用帧 com.hospital.* 命中")

# --- 3. HTML 错误页 ---------------------------------------------------------
add("B-03a", "HTML 错误页", "可清洗可回指", "clean", {
    "text": (
        "<html><head><title>502 Bad Gateway</title></head><body>"
        "<h1>502 Bad Gateway</h1><p>nginx upstream timed out</p>"
        "<script>var x = 1;</script></body></html>"
    ),
}, "HTML 去标签取可见文本，保留异常标记与脚本块计数")

add("B-03b", "HTML 错误页", "可清洗可回指", "clean", {
    "text": (
        "<html><body><pre>java.net.SocketTimeoutException: connect timed out\n"
        "\tat com.hospital.lis.Client.send(Client.java:42)</pre></body></html>"
    ),
}, "HTML 内嵌堆栈：异常类型标记在去标签后仍保留")

# --- 4. 同一错误码不同根因 -------------------------------------------------
add("B-04a", "同一错误码不同根因", "应拆分", "kernel", {
    "current": {
        "event_time": "2026-12-15T10:00:00+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "raw_error_code": "ORA-00020",
        "error_text": "ORA-00020 processes 资源超限，请检查操作系统进程数限制",
        "payload_digest": _digest('{"order_type":"OUTPATIENT"}'),
        "source_ref": "S-<EXAMPLE>-DROP",
        "source_line": 4,
        "cause_hint": "processes",
    },
    "priors": [{
        "event_time": "2026-12-10T10:00:00+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "raw_error_code": "ORA-00020",
        "error_text": "会话数达到上限",
        "payload_digest": _digest('{"order_type":"INPATIENT"}'),
        "source_ref": "TK-EXAMPLE-0202",
        "source_line": 5,
        "root_cause": "会话资源耗尽",
        "cause_hint": "sessions",
        "handled_by": "E1002",
        "cluster_id": "CL-HISOS-SESS",
    }],
}, "同码 ORA-00020 但 cause_hint 不同（processes vs sessions）→ 拆分不自动合并")

add("B-04b", "同一错误码不同根因", "应拆分", "kernel", {
    "current": {
        "event_time": "2026-12-15T11:00:00+08:00",
        "interface_code": "EMR-DOC-SUBMIT",
        "raw_error_code": "HTTP_502",
        "error_text": "502：upstream refused connection，后端进程未监听",
        "payload_digest": _digest('{"doc_id":"D-<EXAMPLE>"}'),
        "source_ref": "S-<EXAMPLE>-DROP",
        "source_line": 6,
        "cause_hint": "upstream-refused",
    },
    "priors": [{
        "event_time": "2026-12-11T11:00:00+08:00",
        "interface_code": "EMR-DOC-SUBMIT",
        "raw_error_code": "HTTP_502",
        "error_text": "502 Bad Gateway，nginx 上游超时",
        "payload_digest": _digest('{"doc_id":"D-<EXAMPLE-2>"}'),
        "source_ref": "TK-EXAMPLE-0203",
        "source_line": 7,
        "root_cause": "上游病历服务无响应",
        "cause_hint": "upstream-timeout",
        "handled_by": "E1003",
        "cluster_id": "CL-EMRDS-BADGW",
    }],
}, "同码 HTTP_502 但 hint 不同（upstream-refused vs upstream-timeout）→ 拆分")

# --- 5. 摘要缺失 -----------------------------------------------------------
add("B-05a", "摘要缺失", "应标归属歧义", "kernel", {
    "current": {
        "event_time": "2026-12-15T12:00:00+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "raw_error_code": "ORA-12154",
        "error_text": "连接超时（报文摘要缺失）",
        "payload_digest": "",
        "source_ref": "S-<EXAMPLE>-DROP",
        "source_line": 8,
    },
    "priors": [
        {
            "event_time": "2026-12-12T08:00:00+08:00",
            "interface_code": "HIS-ORDER-SUBMIT",
            "raw_error_code": "ORA-12154",
            "error_text": "连接超时",
            "payload_digest": _digest('{"order_type":"OUTPATIENT"}'),
            "source_ref": "TK-EXAMPLE-0204",
            "source_line": 9,
            "root_cause": "白名单缺失",
            "cause_hint": "firewall",
            "handled_by": "E1004",
            "cluster_id": "CL-HISOS-FW",
        },
        {
            "event_time": "2026-12-13T09:00:00+08:00",
            "interface_code": "HIS-ORDER-SUBMIT",
            "raw_error_code": "ORA-12154",
            "error_text": "连接超时",
            "payload_digest": _digest('{"order_type":"INPATIENT"}'),
            "source_ref": "TK-EXAMPLE-0205",
            "source_line": 10,
            "root_cause": "监听器配置错误",
            "cause_hint": "listener",
            "handled_by": "E1005",
            "cluster_id": "CL-HISOS-LISTENER",
        },
    ],
}, "摘要缺失且同组先例存在多个不同摘要 → 禁止用空摘要合并不同事实，标归属歧义")

add("B-05b", "摘要缺失", "应退化归簇", "kernel", {
    "current": {
        "event_time": "2026-12-15T13:00:00+08:00",
        "interface_code": "LIS-REPORT-QUERY",
        "raw_error_code": "LW-TIMEOUT",
        "error_text": "报告索引锁等待超时",
        "payload_digest": "",
        "source_ref": "S-<EXAMPLE>-DROP",
        "source_line": 11,
    },
    "priors": [{
        "event_time": "2026-12-14T13:00:00+08:00",
        "interface_code": "LIS-REPORT-QUERY",
        "raw_error_code": "LW-TIMEOUT",
        "error_text": "锁等待超时",
        "payload_digest": _digest('{"report_type":"LAB"}'),
        "source_ref": "TK-EXAMPLE-0206",
        "source_line": 12,
        "root_cause": "批处理长事务占锁",
        "cause_hint": "long-transaction",
        "handled_by": "E1006",
        "cluster_id": "CL-LISRQ-LOCK",
    }],
}, "摘要缺失但组内先例摘要唯一 → 按退化键（接口码+标准化码）归簇，不标歧义")

# --- 6. 多接口码命中 -------------------------------------------------------
_shared = _digest('{"order_type":"OUTPATIENT"}')
add("B-06a", "多接口码命中", "应标归属歧义", "kernel", {
    "current": {
        "event_time": "2026-12-15T14:00:00+08:00",
        "interface_code": "HIS-ORDER-SUBMIT",
        "raw_error_code": "ORA-12154",
        "error_text": "订单提交连接超时",
        "payload_digest": _shared,
        "source_ref": "S-<EXAMPLE>-DROP",
        "source_line": 13,
    },
    "priors": [{
        "event_time": "2026-12-14T14:00:00+08:00",
        "interface_code": "LIS-REPORT-QUERY",
        "raw_error_code": "ORA-12154",
        "error_text": "报告查询连接超时",
        "payload_digest": _shared,
        "source_ref": "TK-EXAMPLE-0207",
        "source_line": 14,
        "root_cause": "网络白名单缺失",
        "cause_hint": "firewall",
        "handled_by": "E1007",
        "cluster_id": "CL-LISRQ-FW",
    }],
}, "同一报文摘要命中其他接口码（HIS vs LIS）→ 归属歧义，拒绝合并")

add("B-06b", "多接口码命中", "应标归属歧义", "kernel", {
    "current": {
        "event_time": "2026-12-15T15:00:00+08:00",
        "interface_code": "",
        "raw_error_code": "ORA-12154",
        "error_text": "HIS 订单提交与 LIS 报告查询均报连接超时，归属待裁定",
        "payload_digest": _shared,
        "source_ref": "S-<EXAMPLE>-DROP",
        "source_line": 15,
        "attribution_ambiguous": True,
    },
    "priors": [],
}, "采集层已标 attribution_ambiguous（接口码置空）→ 交人工裁定，不自动归属")

# --- 7. 乱码行 -------------------------------------------------------------
add("B-07a", "乱码行", "应标不可解析", "clean", {
    "bytes_hex": "fffe8920",  # \xff 超出 GB18030 首字节范围，UTF-8 亦不合法
}, "既非 UTF-8 也非 GB18030 的字节 → 标不可解析（ROW_UNDECODABLE），不产规范化文本")

add("B-07b", "乱码行", "应标不可解析", "file_drop", {
    "garbage_line_hex": "808182fffe",
    "note": "投递 CSV 中一行乱码：标不可解析并计入失败计数，其余行照常入库（不丢弃、不静默改数据）",
}, "文件投递路径的乱码行行为约束")


def main() -> int:
    BOUNDARY_DIR.mkdir(parents=True, exist_ok=True)
    with OUT_PATH.open("w", encoding="utf-8") as handle:
        for case in CASES:
            handle.write(json.dumps(case, ensure_ascii=False) + "\n")
    boundaries = sorted({c["boundary"] for c in CASES})
    assert len(boundaries) == 7, boundaries
    assert len(CASES) == 14, len(CASES)
    print(f"written {OUT_PATH} ({len(CASES)} cases, {len(boundaries)} boundary kinds)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())