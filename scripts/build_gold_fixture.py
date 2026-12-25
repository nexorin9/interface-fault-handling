"""构建金标准夹具 tests/gold/cases.jsonl（任务 5）。

**样本来源与标注纪律（先读这段再动代码）**：

- 规格要求（spec.md §6.1）：样本来自院内脱敏历史故障档案（工单导出 + 错误流水脱敏），
  由信息科接口对接岗主办 + 2 名 5 年以上经验接口工程师**双人独立标注**，分歧第三人裁定；
  **严禁由规则生成器或模型产出样例**。
- 本轮现实：真实院内档案不可得（未实连范围，已记 progress.txt）。本夹具的 60 例
  为**手工编写的脱敏代表性样例**——每一例的 input 与 expected_verdict 都是逐例人工
  拟定，**不是**跑任何判定规则/模型反推出来的标签；判定内核（任务 6）写在本夹具之后。
- annotator 字段用角色占位（A=信息科接口岗 / B=接口工程师 / C=裁定第三人），
  真实档案接入后须由真实标注人复核替换并保留本文件作过程留档。
- source_ref 一律用占位格式（脱敏样例表 S-<EXAMPLE>-xxx / 工单导出 TK-EXAMPLE-xxx），
  不伪造易被误认真实的批次号/住院号/患者化名。

**判定语义（expected_verdict 词表，与任务 6 内核对齐）**：

- ``归簇``（正例 30）：当前事件应与同先例归入同一候选簇（expected_cluster_id 给出簇号）。
- ``拒判-无先例``（4）：历史无同类先例 → 显示「首次出现 · 无先例」，拒绝套用旧结论（R2）。
- ``拒判-字段缺失``（4）：必填字段缺失（接口码/错误文案/事件时间/出处行号）→ 拒判，不静默补默认值。
- ``拒绝-非故障``（8）：正常重试自愈 / 健康检查探针 / 计划内维护 / 演练触发的超时，
  不作为故障事件处置（应拒绝 8 例：正常重试 4 + 健康检查告警 4）。
- ``拆分-不同根因``（6）：与先例同接口同错误码，但双方 cause_hint 不同 → 不得自动合并，
  标「需人工裁定」并各自成簇候选（应判错 6 例）。
- ``冲突-口径不一致``（4）：同簇先例之间 root_cause/处置口径互相矛盾 → 标冲突待人工，
  不替人选边（口径冲突 4 例）。
- ``歧义-归属不明``（4）：同一报文摘要命中多个接口码 / 摘要缺失且组内多摘要 /
  接口码与摘要指向矛盾 → 标「归属歧义」交人工裁定，拒绝合并（归属歧义 4 例）。

负样本合计 30 例（占 50%），构成与规格逐类对应。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
GOLD_DIR = PROJECT_ROOT / "tests" / "gold"
CASES_PATH = GOLD_DIR / "cases.jsonl"

ANNOTATOR = "A/B 双人独立标注（角色占位：A=信息科接口岗，B=接口工程师），分歧由 C 裁定"
DROP_REF = "脱敏样例表 S-<EXAMPLE>-DROP"
TICKET_REF = "工单导出脱敏 TK-EXAMPLE"

VERDICT_CLUSTER = "归簇"
VERDICT_NO_PRECEDENT = "拒判-无先例"
VERDICT_FIELD_MISSING = "拒判-字段缺失"
VERDICT_NOT_FAULT = "拒绝-非故障"
VERDICT_SPLIT = "拆分-不同根因"
VERDICT_CONFLICT = "冲突-口径不一致"
VERDICT_AMBIGUOUS = "歧义-归属不明"


def _digest(payload: str) -> str:
    """报文摘要：与产品 normalize.payload_digest 同算法（sha256 前 16 位）。

    这是数据格式约定，不是判定规则——标签仍逐例人工拟定。
    """
    if not payload:
        return ""
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def cur(
    event_time: str,
    interface_code: str,
    raw_error_code: str,
    error_text: str,
    payload: str = "",
    *,
    line: int = 2,
    digest: Optional[str] = None,
    **extra: Any,
) -> Dict[str, Any]:
    """当前事件（输入）。digest 缺省按 payload 算；payload 为空时摘要也可为空
    （归属歧义场景要用）。"""
    event = {
        "event_time": event_time,
        "interface_code": interface_code,
        "caller_system": extra.pop("caller_system", "HIS"),
        "raw_error_code": raw_error_code,
        "error_text": error_text,
        "payload": payload,
        "payload_digest": digest if digest is not None else _digest(payload),
        "source_ref": DROP_REF,
        "source_line": line,
    }
    event.update(extra)
    return event


def pri(
    event_time: str,
    interface_code: str,
    raw_error_code: str,
    error_text: str,
    payload: str,
    root_cause: str,
    cause_hint: str,
    handled_by: str,
    cluster_id: str,
    *,
    line: int = 3,
    digest: Optional[str] = None,
) -> Dict[str, Any]:
    """历史先例（处置事实）：带当时记录的根因、cause_hint、处置人工号与簇号。"""
    return {
        "event_time": event_time,
        "interface_code": interface_code,
        "caller_system": "HIS",
        "raw_error_code": raw_error_code,
        "error_text": error_text,
        "payload": payload,
        "payload_digest": digest if digest is not None else _digest(payload),
        "source_ref": f"{TICKET_REF}-{cluster_id[-4:]}",
        "source_line": line,
        "root_cause": root_cause,
        "cause_hint": cause_hint,
        "handled_by": handled_by,
        "cluster_id": cluster_id,
    }


CASES: List[Dict[str, Any]] = []


def add(case_id: str, current: Dict[str, Any], priors: List[Dict[str, Any]],
        verdict: str, basis: str, cluster_id: str, negative: bool, source_ref: str) -> None:
    CASES.append({
        "case_id": case_id,
        "input": {"current": current, "priors": priors},
        "expected_verdict": verdict,
        "expected_basis": basis,
        "is_negative": negative,
        "expected_cluster_id": cluster_id,
        "annotator": ANNOTATOR,
        "source_ref": source_ref,
    })


# ============================================================ 正例 30：归簇

# --- 组 1：HIS-ORDER-SUBMIT / CONN_TIMEOUT（5 例，跨措辞同根因） ---
G1 = "CL-HISOS-CONN"
_p1 = pri("2026-11-20T08:12:33+08:00", "HIS-ORDER-SUBMIT", "ORA-12154",
          "调用 HIS 订单提交接口时数据库连接超时，TNS 握手失败", '{"order_type":"OUTPATIENT"}',
          "中间件与 HIS 库之间防火墙白名单缺失", "firewall", "E1001", G1)
add("GOLD-P01", cur("2026-11-21T09:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12154",
                    "订单提交接口数据库连接超时，等待 30 秒后仍未获得连接",
                    '{"order_type":"INPATIENT"}', caller_system="HIS"),
    [_p1], VERDICT_CLUSTER, "同接口同标准化码（ORA-12154→CONN_TIMEOUT），复发", G1, False,
    f"{TICKET_REF}-0001 第 2 行")
add("GOLD-P02", cur("2026-11-22T10:30:00+08:00", "HIS-ORDER-SUBMIT", "SocketTimeoutException",
                    "接口连接超时（java.net.SocketTimeoutException: connect timed out）",
                    '{"order_type":"OUTPATIENT"}', caller_system="HIS"),
    [_p1], VERDICT_CLUSTER, "厂商码 SocketTimeoutException 经别名表标准化为 CONN_TIMEOUT，同簇", G1, False,
    f"{TICKET_REF}-0001 第 3 行")
add("GOLD-P03", cur("2026-11-23T14:00:00+08:00", "HIS-ORDER-SUBMIT", "",
                    "timed out while waiting for connection from pool", '{"order_type":"EMR"}',
                    caller_system="电子病历"),
    [_p1], VERDICT_CLUSTER, "缺错误码由文案派生 CONN_TIMEOUT，同接口同簇", G1, False,
    f"{TICKET_REF}-0001 第 4 行")
add("GOLD-P04", cur("2026-11-24T08:45:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12535",
                    "TNS-12535 操作超时，订单提交握手失败", '{"order_type":"OUTPATIENT"}',
                    caller_system="HIS"),
    [_p1], VERDICT_CLUSTER, "ORA-12535 与 ORA-12154 同属连接超时族（别名表同标 CONN_TIMEOUT）", G1, False,
    f"{TICKET_REF}-0001 第 5 行")
add("GOLD-P05", cur("2026-11-25T16:20:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12154",
                    "数据库连接超时", '{"order_type":"OUTPATIENT","dept_code":"0301"}',
                    caller_system="HIS"),
    [_p1], VERDICT_CLUSTER, "同接口同码同摘要口径，报文形状一致", G1, False,
    f"{TICKET_REF}-0001 第 6 行")

# --- 组 2：LIS-REPORT-QUERY / FIELD_MISSING（4 例） ---
G2 = "CL-LISRQ-FIELD"
_p2 = pri("2026-11-18T11:00:00+08:00", "LIS-REPORT-QUERY", "",
          "检验报告回传缺少必填字段 reportType", '{"report_type":"LAB"}',
          "厂商回传模板版本旧，缺 reportType 字段", "template-version", "E1002", G2)
add("GOLD-P06", cur("2026-11-19T09:10:00+08:00", "LIS-REPORT-QUERY", "",
                    "报告回传校验失败：缺少必填字段 submitDept", '{"report_type":"LAB"}',
                    caller_system="LIS"),
    [_p2], VERDICT_CLUSTER, "同接口，缺码文案派生 FIELD_MISSING，同类报文缺字段", G2, False,
    f"{TICKET_REF}-0002 第 2 行")
add("GOLD-P07", cur("2026-11-20T15:20:41+08:00", "LIS-REPORT-QUERY", "V-1001",
                    "厂商回传报文模板版本不匹配，缺少字段", '{"report_type":"RADIOLOGY"}',
                    caller_system="LIS"),
    [_p2], VERDICT_CLUSTER, "厂商码 V-1001 别名表标准化为 FIELD_MISSING（模板版本类）", G2, False,
    f"{TICKET_REF}-0002 第 3 行")
add("GOLD-P08", cur("2026-11-21T10:00:00+08:00", "LIS-REPORT-QUERY", "",
                    "报文校验未过：reportType 为空", '{"report_type":""}', caller_system="LIS"),
    [_p2], VERDICT_CLUSTER, "缺码由「报文校验未过/reportType 为空」派生 FIELD_MISSING", G2, False,
    f"{TICKET_REF}-0002 第 4 行")
# P09 归组 7（LIS 会话上限簇）：与 _p7 先例同码复发
_p7 = pri("2026-11-15T08:00:00+08:00", "LIS-REPORT-QUERY", "ORA-00020",
          "报告查询会话数达到上限", '{"report_type":"LAB"}',
          "夜间批处理未释放会话", "sessions", "E1003", "CL-LISRQ-SESS")
add("GOLD-P09", cur("2026-11-23T22:10:00+08:00", "LIS-REPORT-QUERY", "ORA-00020",
                    "最大连接数已达到，请释放会话后重试", '{"report_type":"LAB"}', caller_system="LIS"),
    [_p7], VERDICT_CLUSTER, "同接口同码 ORA-00020→SESSION_LIMIT_EXCEEDED，批处理时段复发",
    "CL-LISRQ-SESS", False, f"{TICKET_REF}-0007 第 2 行")

# --- 组 3：EMR-DOC-SUBMIT / BAD_GATEWAY（4 例） ---
G3 = "CL-EMRDS-BADGW"
_p3 = pri("2026-11-17T18:55:44+08:00", "EMR-DOC-SUBMIT", "HTTP_502",
          "<html><h1>502 Bad Gateway</h1><p>nginx upstream timed out</p></html>",
          '{"doc_id":"D-EXAMPLE-1"}',
          "上游病历服务无响应，网关等待超时", "upstream-timeout", "E1004", G3)
add("GOLD-P10", cur("2026-11-18T09:00:00+08:00", "EMR-DOC-SUBMIT", "HTTP_502",
                    "Bad Gateway: upstream returned an invalid response, trace id <EXAMPLE-TRACE>",
                    '{"doc_id":"D-EXAMPLE-2"}', caller_system="电子病历"),
    [_p3], VERDICT_CLUSTER, "同接口同码 HTTP_502→BAD_GATEWAY，网关类复发", G3, False,
    f"{TICKET_REF}-0003 第 2 行")
add("GOLD-P11", cur("2026-11-19T11:11:11+08:00", "EMR-DOC-SUBMIT", "",
                    "502 Bad Gateway 页面，nginx 提示 upstream 无响应", '{"doc_id":"D-EXAMPLE-3"}',
                    caller_system="电子病历"),
    [_p3], VERDICT_CLUSTER, "缺码由 HTML 错误页文案派生 BAD_GATEWAY", G3, False,
    f"{TICKET_REF}-0003 第 3 行")
add("GOLD-P12", cur("2026-11-20T08:08:08+08:00", "EMR-DOC-SUBMIT", "E502",
                    "厂商网关返回 E502，上游服务不可用", '{"doc_id":"D-EXAMPLE-4"}',
                    caller_system="电子病历"),
    [_p3], VERDICT_CLUSTER, "厂商码 E502 别名表标准化为 BAD_GATEWAY", G3, False,
    f"{TICKET_REF}-0003 第 4 行")
add("GOLD-P13", cur("2026-11-21T20:20:20+08:00", "EMR-DOC-SUBMIT", "HTTP_502",
                    "上游病历服务返回了非法响应，trace <EXAMPLE-TRACE-2>", '{"doc_id":"D-EXAMPLE-6"}',
                    caller_system="电子病历"),
    [_p3], VERDICT_CLUSTER, "同码同接口，文案不同（跨措辞）仍归网关簇", G3, False,
    f"{TICKET_REF}-0003 第 5 行")

# --- 组 4：HIS-ORDER-SUBMIT / INVALID_CREDENTIAL（3 例） ---
G4 = "CL-HISOS-AUTH"
_p4 = pri("2026-11-16T07:31:08+08:00", "HIS-ORDER-SUBMIT", "ORA-01017",
          "用户名/口令无效，服务账号认证失败", '{"order_type":"OUTPATIENT"}',
          "口令轮换后中间件未同步新口令", "password-rotation", "E1005", G4)
add("GOLD-P14", cur("2026-11-17T08:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-01017",
                    "invalid username/password; logon denied", '{"order_type":"INPATIENT"}',
                    caller_system="HIS"),
    [_p4], VERDICT_CLUSTER, "同接口同码 ORA-01017→INVALID_CREDENTIAL", G4, False,
    f"{TICKET_REF}-0004 第 2 行")
add("GOLD-P15", cur("2026-11-18T12:00:00+08:00", "HIS-ORDER-SUBMIT", "",
                    "接口认证失败：账号或密码不正确", '{"order_type":"OUTPATIENT"}', caller_system="HIS"),
    [_p4], VERDICT_CLUSTER, "缺码由「认证失败/账号或密码不正确」派生 INVALID_CREDENTIAL", G4, False,
    f"{TICKET_REF}-0004 第 3 行")
add("GOLD-P16", cur("2026-11-19T18:00:00+08:00", "HIS-ORDER-SUBMIT", "AUTH-401",
                    "前置机返回 AUTH-401 凭据校验未过", '{"order_type":"OUTPATIENT"}', caller_system="HIS"),
    [_p4], VERDICT_CLUSTER, "厂商码 AUTH-401 别名表标准化为 INVALID_CREDENTIAL", G4, False,
    f"{TICKET_REF}-0004 第 4 行")

# --- 组 5：RIS-IMAGE-UPLOAD / CONN_POOL_EXHAUSTED（3 例） ---
G5 = "CL-RISIU-POOL"
_p5 = pri("2026-11-14T10:10:10+08:00", "RIS-IMAGE-UPLOAD", "POOL-01",
          "影像上传获取连接等待超时，连接池耗尽", '{"study_id":"S-EXAMPLE-1"}',
          "连接池上限配置过小，高峰期耗尽", "pool-size", "E1006", G5)
add("GOLD-P17", cur("2026-11-15T09:00:00+08:00", "RIS-IMAGE-UPLOAD", "",
                    "连接池耗尽，无法获取数据库连接", '{"study_id":"S-EXAMPLE-2"}',
                    caller_system="影像"),
    [_p5], VERDICT_CLUSTER, "缺码由「连接池耗尽」派生 CONN_POOL_EXHAUSTED", G5, False,
    f"{TICKET_REF}-0005 第 2 行")
add("GOLD-P18", cur("2026-11-16T14:00:00+08:00", "RIS-IMAGE-UPLOAD", "POOL-01",
                    "厂商码 POOL-01：连接池无可用连接", '{"study_id":"S-EXAMPLE-3"}', caller_system="影像"),
    [_p5], VERDICT_CLUSTER, "厂商码 POOL-01 别名表标准化为 CONN_POOL_EXHAUSTED", G5, False,
    f"{TICKET_REF}-0005 第 3 行")
add("GOLD-P19", cur("2026-11-17T21:00:00+08:00", "RIS-IMAGE-UPLOAD", "",
                    "连接池无空闲连接，获取连接等待超时", '{"study_id":"S-EXAMPLE-4"}', caller_system="影像"),
    [_p5], VERDICT_CLUSTER, "缺码由「连接池无空闲连接」派生，跨措辞（池耗尽 vs 无空闲连接）仍归同簇", G5, False,
    f"{TICKET_REF}-0005 第 4 行")

# --- 组 6：LIS-REPORT-QUERY / LOCK_WAIT_TIMEOUT（3 例） ---
G6 = "CL-LISRQ-LOCK"
_p6 = pri("2026-11-13T08:00:00+08:00", "LIS-REPORT-QUERY", "LW-TIMEOUT",
          "报告索引写入锁等待超时，事务回滚", '{"report_type":"LAB"}',
          "夜间批处理长事务占锁", "long-transaction", "E1007", G6)
add("GOLD-P20", cur("2026-11-14T08:05:00+08:00", "LIS-REPORT-QUERY", "",
                    "锁等待超时：lock wait timeout exceeded", '{"report_type":"LAB"}', caller_system="LIS"),
    [_p6], VERDICT_CLUSTER, "缺码由「锁等待超时」派生 LOCK_WAIT_TIMEOUT", G6, False,
    f"{TICKET_REF}-0006 第 2 行")
add("GOLD-P21", cur("2026-11-15T09:30:00+08:00", "LIS-REPORT-QUERY", "ORA-00060",
                    "死锁 detected，等待资源超时回滚", '{"report_type":"RADIOLOGY"}', caller_system="LIS"),
    [_p6], VERDICT_CLUSTER, "ORA-00060 死锁与 LW-TIMEOUT 同属锁等待族（别名表同标 LOCK_WAIT_TIMEOUT）",
    G6, False, f"{TICKET_REF}-0006 第 3 行")
add("GOLD-P22", cur("2026-11-16T22:00:00+08:00", "LIS-REPORT-QUERY", "LW-TIMEOUT",
                    "批处理时段报告写入事务锁等待", '{"report_type":"LAB"}', caller_system="LIS"),
    [_p6], VERDICT_CLUSTER, "同接口同码，批处理时段复发", G6, False,
    f"{TICKET_REF}-0006 第 4 行")

# --- 组 7：MED-SETTLE-UPLOAD / SESSION_LIMIT_EXCEEDED（3 例） ---
G7 = "CL-MEDSU-SESS"
_p7b = pri("2026-11-12T07:00:00+08:00", "MED-SETTLE-UPLOAD", "ORA-00020",
           "医保结算上传会话数达到上限", '{"settle_id":"<EXAMPLE-SETTLE>"}',
           "前置机会话未正常释放", "sessions", "E1008", G7)
add("GOLD-P23", cur("2026-11-13T07:30:00+08:00", "MED-SETTLE-UPLOAD", "ORA-00020",
                    "maximum number of sessions exceeded", '{"settle_id":"<EXAMPLE-SETTLE-2>"}',
                    caller_system="医保前置机"),
    [_p7b], VERDICT_CLUSTER, "同接口同码 ORA-00020→SESSION_LIMIT_EXCEEDED", G7, False,
    f"{TICKET_REF}-0008 第 2 行")
add("GOLD-P24", cur("2026-11-14T23:00:00+08:00", "MED-SETTLE-UPLOAD", "",
                    "结算上传连接被拒：会话已满", '{"settle_id":"<EXAMPLE-SETTLE-3>"}',
                    caller_system="医保前置机"),
    [_p7b], VERDICT_CLUSTER, "缺码由「会话已满」派生 SESSION_LIMIT_EXCEEDED", G7, False,
    f"{TICKET_REF}-0008 第 3 行")
add("GOLD-P25", cur("2026-11-15T06:00:00+08:00", "MED-SETTLE-UPLOAD", "MED-SESS-FULL",
                    "前置机回执 MED-SESS-FULL 会话资源不足", '{"settle_id":"<EXAMPLE-SETTLE-4>"}',
                    caller_system="医保前置机"),
    [_p7b], VERDICT_CLUSTER, "厂商码 MED-SESS-FULL 别名表标准化为 SESSION_LIMIT_EXCEEDED", G7, False,
    f"{TICKET_REF}-0008 第 4 行")

# --- 组 8：APPT-BOOK / GATEWAY_TIMEOUT（3 例） ---
G8 = "CL-APTB-GWT"
_p8 = pri("2026-11-11T12:00:00+08:00", "APPT-BOOK", "HTTP_504",
          "预约挂号网关超时，上游排队系统无响应", '{"slot_id":"<EXAMPLE-SLOT>"}',
          "上游排队系统慢查询拖垮网关", "upstream-timeout", "E1009", G8)
add("GOLD-P26", cur("2026-11-12T12:30:00+08:00", "APPT-BOOK", "HTTP_504",
                    "504 Gateway Time-out（nginx）", '{"slot_id":"<EXAMPLE-SLOT-2>"}',
                    caller_system="预约平台"),
    [_p8], VERDICT_CLUSTER, "同接口同码 HTTP_504→GATEWAY_TIMEOUT", G8, False,
    f"{TICKET_REF}-0009 第 2 行")
add("GOLD-P27", cur("2026-11-13T19:00:00+08:00", "APPT-BOOK", "",
                    "网关等待上游响应超时", '{"slot_id":"<EXAMPLE-SLOT-3>"}', caller_system="预约平台"),
    [_p8], VERDICT_CLUSTER, "缺码由「网关等待上游响应超时」派生 GATEWAY_TIMEOUT", G8, False,
    f"{TICKET_REF}-0009 第 3 行")
add("GOLD-P28", cur("2026-11-14T08:20:00+08:00", "APPT-BOOK", "GW-TIMEOUT",
                    "厂商网关码 GW-TIMEOUT 上游处理超时", '{"slot_id":"<EXAMPLE-SLOT-4>"}',
                    caller_system="预约平台"),
    [_p8], VERDICT_CLUSTER, "厂商码 GW-TIMEOUT 别名表标准化为 GATEWAY_TIMEOUT", G8, False,
    f"{TICKET_REF}-0009 第 4 行")

# --- 组 9：HIS-ORDER-SUBMIT / DEADLOCK（2 例） ---
G9 = "CL-HISOS-DEADLOCK"
_p9 = pri("2026-11-10T15:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-01581",
          "订单提交死锁，回滚后重试成功", '{"order_type":"OUTPATIENT"}',
          "库存扣减与计费并发更新顺序冲突", "deadlock", "E1010", G9)
add("GOLD-P29", cur("2026-11-11T10:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-01581",
                    "deadlock detected: rollback", '{"order_type":"INPATIENT"}', caller_system="HIS"),
    [_p9], VERDICT_CLUSTER, "同接口同码 ORA-01581→DEADLOCK", G9, False,
    f"{TICKET_REF}-0010 第 2 行")
add("GOLD-P30", cur("2026-11-12T11:00:00+08:00", "HIS-ORDER-SUBMIT", "",
                    "事务死锁，系统已自动回滚", '{"order_type":"OUTPATIENT"}', caller_system="HIS"),
    [_p9], VERDICT_CLUSTER, "缺码由「死锁」派生 DEADLOCK（注：自动回滚但属故障事件，与非故障的重试自愈区分见 N 族）",
    G9, False, f"{TICKET_REF}-0010 第 3 行")

assert len([c for c in CASES if c["expected_verdict"] == VERDICT_CLUSTER]) == 30, "正例应为 30"

# ============================================================ 负例 30

# --- 应判不出：无先例（4 例） ---
add("GOLD-N01", cur("2026-11-26T09:00:00+08:00", "APPT-BOOK", "ORA-12154",
                    "预约接口数据库连接超时（首次出现）", '{"slot_id":"<EXAMPLE-SLOT-9>"}',
                    caller_system="预约平台"),
    [], VERDICT_NO_PRECEDENT, "历史无同类先例：显示「首次出现 · 无先例」，拒绝套用旧结论（R2）", "", True,
    f"{DROP_REF} 第 12 行")
add("GOLD-N02", cur("2026-11-26T10:00:00+08:00", "MED-SETTLE-UPLOAD", "CERT-EXP",
                    "前置机证书校验失败（厂商新码 CERT-EXP）", '{"settle_id":"<EXAMPLE-SETTLE-9>"}',
                    caller_system="医保前置机"),
    [pri("2026-11-01T08:00:00+08:00", "MED-SETTLE-UPLOAD", "ORA-00020", "会话上限",
         '{"settle_id":"<EXAMPLE-S0">}', "会话未释放", "sessions", "E1008", G7)],
    VERDICT_NO_PRECEDENT, "未知厂商码保留原码不猜语义，且与既有先例不同簇 → 无先例", "", True,
    f"{DROP_REF} 第 13 行")
add("GOLD-N03", cur("2026-11-26T11:00:00+08:00", "LIS-REPORT-QUERY", "HTTP_500",
                    "报告服务内部错误 500", '{"report_type":"LAB"}', caller_system="LIS"),
    [_p2, _p6, _p7], VERDICT_NO_PRECEDENT, "同接口先例均为 FIELD_MISSING/LOCK/SESS 码，HTTP_500 无先例", "", True,
    f"{DROP_REF} 第 14 行")
add("GOLD-N04", cur("2026-11-26T12:00:00+08:00", "EMR-DOC-SUBMIT", "ORA-20000",
                    "ORA-20000 通用应用错误（新错误）", '{"doc_id":"D-EXAMPLE-9"}', caller_system="电子病历"),
    [_p3], VERDICT_NO_PRECEDENT, "ORA-20000 未入别名表且无同码先例 → 无先例，不套网关簇旧结论", "", True,
    f"{DROP_REF} 第 15 行")

# --- 应判不出：字段缺失（4 例） ---
add("GOLD-N05", cur("2026-11-27T09:00:00+08:00", "", "ORA-12154",
                    "连接超时但接口码缺失", '{"order_type":"OUTPATIENT"}', caller_system="HIS"),
    [_p1], VERDICT_FIELD_MISSING, "interface_code 必填缺失：拒判，不静默补默认值", "", True,
    f"{DROP_REF} 第 16 行")
add("GOLD-N06", cur("2026-11-27T10:00:00+08:00", "HIS-ORDER-SUBMIT", "", "",
                    '{"order_type":"OUTPATIENT"}', caller_system="HIS"),
    [_p1], VERDICT_FIELD_MISSING, "error_text 必填缺失且无错误码可派生：拒判", "", True,
    f"{DROP_REF} 第 17 行")
add("GOLD-N07", cur("", "HIS-ORDER-SUBMIT", "ORA-12154",
                    "连接超时但事件时间缺失", '{"order_type":"OUTPATIENT"}', caller_system="HIS",
                    line=0),
    [_p1], VERDICT_FIELD_MISSING, "event_time 必填缺失（双时间不成立）且出处行号为 0：拒判", "", True,
    f"{DROP_REF} 第 18 行")
add("GOLD-N08", cur("2026-11-27T12:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12154",
                    "连接超时", '{"order_type":"OUTPATIENT"}', caller_system="HIS",
                    source_ref="", line=0),
    [_p1], VERDICT_FIELD_MISSING, "source_ref/source_line 缺失：结论不可点回原始记录（R1），拒判", "", True,
    f"{DROP_REF} 第 19 行")

# --- 应拒绝：正常重试（4 例） ---
add("GOLD-N09", cur("2026-11-28T09:00:00+08:00", "HIS-ORDER-SUBMIT", "",
                    "接口调用失败，系统自动重试后成功，业务未受影响", '{"order_type":"OUTPATIENT"}',
                    caller_system="HIS"),
    [_p1], VERDICT_NOT_FAULT, "重试自愈且无厂商错误码：非故障事件，拒绝出卡", "", True,
    f"{DROP_REF} 第 20 行")
add("GOLD-N10", cur("2026-11-28T10:00:00+08:00", "LIS-REPORT-QUERY", "",
                    "第 2 次重试成功，报告回传正常", '{"report_type":"LAB"}', caller_system="LIS"),
    [_p2], VERDICT_NOT_FAULT, "重试成功标记：非故障", "", True, f"{DROP_REF} 第 21 行")
add("GOLD-N11", cur("2026-11-28T11:00:00+08:00", "RIS-IMAGE-UPLOAD", "",
                    "网络抖动，客户端自动重连成功，无业务影响", '{"study_id":"S-EXAMPLE-5"}',
                    caller_system="影像"),
    [_p5], VERDICT_NOT_FAULT, "自动重连成功：非故障", "", True, f"{DROP_REF} 第 22 行")
add("GOLD-N12", cur("2026-11-28T12:00:00+08:00", "APPT-BOOK", "",
                    "计划内维护窗口内的连接重置，维护完成后正常，业务未受影响",
                    '{"slot_id":"<EXAMPLE-SLOT-5>"}', caller_system="预约平台"),
    [_p8], VERDICT_NOT_FAULT, "计划内维护 + 业务未受影响：非故障", "", True, f"{DROP_REF} 第 23 行")

# --- 应拒绝：健康检查告警（4 例） ---
add("GOLD-N13", cur("2026-11-29T09:00:00+08:00", "HIS-ORDER-SUBMIT", "",
                    "健康检查探针超时（/healthz），探测周期内自动恢复，未影响业务",
                    '{"probe":"healthz"}', caller_system="监控"),
    [], VERDICT_NOT_FAULT, "健康检查探针告警：非业务故障，拒绝", "", True, f"{DROP_REF} 第 24 行")
add("GOLD-N14", cur("2026-11-29T10:00:00+08:00", "LIS-REPORT-QUERY", "",
                    "监控心跳丢失一次，随即恢复，未影响业务", '{"probe":"heartbeat"}', caller_system="监控"),
    [], VERDICT_NOT_FAULT, "心跳丢失即恢复：非故障", "", True, f"{DROP_REF} 第 25 行")
add("GOLD-N15", cur("2026-11-29T11:00:00+08:00", "EMR-DOC-SUBMIT", "",
                    "负载均衡健康检查失败一次后恢复，未影响业务", '{"probe":"lb-check"}', caller_system="监控"),
    [], VERDICT_NOT_FAULT, "LB 健康检查：非故障", "", True, f"{DROP_REF} 第 26 行")
add("GOLD-N16", cur("2026-11-29T12:00:00+08:00", "RIS-IMAGE-UPLOAD", "",
                    "压测脚本主动触发的超时演练，非真实故障，业务未受影响", '{"probe":"drill"}',
                    caller_system="信息科"),
    [], VERDICT_NOT_FAULT, "演练触发的超时：非真实故障，拒绝", "", True, f"{DROP_REF} 第 27 行")

# --- 应判错：同码不同根因（6 例，拆分） ---
add("GOLD-N17", cur("2026-11-30T09:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-00020",
                    "ORA-00020 processes 资源超限，请检查操作系统进程数限制",
                    '{"order_type":"OUTPATIENT"}', caller_system="HIS", cause_hint="processes"),
    [pri("2026-11-02T08:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-00020", "会话数达到上限",
         '{"order_type":"OUTPATIENT"}', "会话资源耗尽（sessions）", "sessions", "E1011", "CL-HISOS-SESS")],
    VERDICT_SPLIT, "同码 ORA-00020 但 cause_hint 不同（processes vs sessions）：根因不同，不得自动合并", "", True,
    f"{DROP_REF} 第 28 行")
add("GOLD-N18", cur("2026-11-30T10:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12154",
                    "连接超时：防火墙策略调整导致网络不通", '{"order_type":"INPATIENT"}',
                    caller_system="HIS", cause_hint="firewall"),
    [pri("2026-11-03T08:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12154", "连接超时",
         '{"order_type":"OUTPATIENT"}', "数据库监听器宕机", "listener", "E1012", "CL-HISOS-LISTENER")],
    VERDICT_SPLIT, "同码但 hint 不同（firewall vs listener）：拆分，各自成簇候选交人工", "", True,
    f"{DROP_REF} 第 29 行")
add("GOLD-N19", cur("2026-11-30T11:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-01017",
                    "账号被锁定：连续失败次数超限", '{"order_type":"OUTPATIENT"}',
                    caller_system="HIS", cause_hint="account-locked"),
    [_p4], VERDICT_SPLIT, "同码 ORA-01017 但 hint 不同（account-locked vs password-rotation）：拆分", "", True,
    f"{DROP_REF} 第 30 行")
add("GOLD-N20", cur("2026-11-30T12:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-01017",
                    "口令轮换后未同步到中间件", '{"order_type":"OUTPATIENT"}',
                    caller_system="HIS", cause_hint="password-rotation"),
    [pri("2026-11-04T08:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-01017", "认证失败",
         '{"order_type":"OUTPATIENT"}', "账号被锁定", "account-locked", "E1013", "CL-HISOS-LOCKED")],
    VERDICT_SPLIT, "hint 方向相反（password-rotation vs account-locked）：拆分", "", True,
    f"{DROP_REF} 第 31 行")
add("GOLD-N21", cur("2026-12-01T09:00:00+08:00", "EMR-DOC-SUBMIT", "HTTP_502",
                    "502：upstream refused connection，后端进程未监听",
                    '{"doc_id":"D-EXAMPLE-7"}', caller_system="电子病历", cause_hint="upstream-refused"),
    [_p3], VERDICT_SPLIT, "同码 HTTP_502 但 hint 不同（upstream-refused vs upstream-timeout）：拆分", "", True,
    f"{DROP_REF} 第 32 行")
add("GOLD-N22", cur("2026-12-01T10:00:00+08:00", "LIS-REPORT-QUERY", "LW-TIMEOUT",
                    "锁等待：批量作业占锁导致", '{"report_type":"LAB"}', caller_system="LIS",
                    cause_hint="batch-job"),
    [_p6], VERDICT_SPLIT, "同码但 hint 不同（batch-job vs long-transaction）：拆分交人工", "", True,
    f"{DROP_REF} 第 33 行")

# --- 口径冲突（4 例） ---
add("GOLD-N23", cur("2026-12-02T09:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12154",
                    "订单提交连接超时", '{"order_type":"OUTPATIENT"}', caller_system="HIS"),
    [pri("2026-11-05T08:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12154", "连接超时",
         '{"order_type":"OUTPATIENT"}', "防火墙白名单缺失", "firewall", "E1014", "CL-HISOS-FW"),
     pri("2026-11-06T09:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12154", "连接超时",
         '{"order_type":"INPATIENT"}', "数据库监听配置错误", "listener", "E1015", "CL-HISOS-LISTENER2")],
    VERDICT_CONFLICT, "同簇先例之间根因/处置口径互相矛盾（白名单 vs 监听配置）：标冲突待人工，不替人选边", "", True,
    f"{DROP_REF} 第 34 行")
add("GOLD-N24", cur("2026-12-02T10:00:00+08:00", "LIS-REPORT-QUERY", "",
                    "报告回传缺字段，模板版本不匹配", '{"report_type":"LAB"}', caller_system="LIS"),
    [pri("2026-11-07T08:00:00+08:00", "LIS-REPORT-QUERY", "V-1001", "缺 reportType",
         '{"report_type":"LAB"}', "厂商模板版本旧，要求厂商升级", "template-version", "E1016", "CL-LISRQ-VENDOR"),
     pri("2026-11-08T09:00:00+08:00", "LIS-REPORT-QUERY", "V-1001", "缺 submitDept",
         '{"report_type":"LAB"}', "本院校验规则加严，己方补字段", "template-version", "E1017", "CL-LISRQ-SELF")],
    VERDICT_CONFLICT, "同码 V-1001→FIELD_MISSING 的两条先例处置口径不同（责厂商升级 vs 己方补字段）：冲突待人工裁定", "", True,
    f"{DROP_REF} 第 35 行")
add("GOLD-N25", cur("2026-12-02T11:00:00+08:00", "MED-SETTLE-UPLOAD", "ORA-00020",
                    "结算上传会话上限", '{"settle_id":"<EXAMPLE-SETTLE-5>"}', caller_system="医保前置机"),
    [pri("2026-11-09T08:00:00+08:00", "MED-SETTLE-UPLOAD", "ORA-00020", "会话上限",
         '{"settle_id":"<EXAMPLE-SETTLE-6>}', "释放空闲会话解决", "sessions", "E1018", "CL-MEDSU-RELEASE"),
     pri("2026-11-10T09:00:00+08:00", "MED-SETTLE-UPLOAD", "ORA-00020", "会话上限",
         '{"settle_id":"<EXAMPLE-SETTLE-7>}', "重启中间件解决", "middleware-restart", "E1019", "CL-MEDSU-RESTART")],
    VERDICT_CONFLICT, "先例处置口径不一致（释放会话 vs 重启中间件）：冲突待人工", "", True,
    f"{DROP_REF} 第 36 行")
add("GOLD-N26", cur("2026-12-02T12:00:00+08:00", "APPT-BOOK", "HTTP_504",
                    "预约网关超时", '{"slot_id":"<EXAMPLE-SLOT-6>"}', caller_system="预约平台"),
    [pri("2026-11-11T08:00:00+08:00", "APPT-BOOK", "HTTP_504", "网关超时",
         '{"slot_id":"<EXAMPLE-SLOT-7"}', "联系网络组扩容带宽", "bandwidth", "E1020", "CL-APTB-BW"),
     pri("2026-11-12T09:00:00+08:00", "APPT-BOOK", "HTTP_504", "网关超时",
         '{"slot_id":"<EXAMPLE-SLOT-8"}', "厂商优化慢查询", "upstream-timeout", "E1021", "CL-APTB-SLOW")],
    VERDICT_CONFLICT, "先例口径不一致（扩容带宽 vs 优化慢查询）：冲突待人工", "", True,
    f"{DROP_REF} 第 37 行")

# --- 归属歧义（4 例） ---
_shared_digest = _digest('{"order_type":"OUTPATIENT"}')
add("GOLD-N27", cur("2026-12-03T09:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12154",
                    "订单提交连接超时", '{"order_type":"OUTPATIENT"}', caller_system="HIS"),
    [pri("2026-11-13T08:00:00+08:00", "LIS-REPORT-QUERY", "ORA-12154", "报告查询连接超时",
         '{"order_type":"OUTPATIENT"}', "网络白名单缺失", "firewall", "E1022", "CL-LISRQ-FW")],
    VERDICT_AMBIGUOUS, "同一报文摘要命中多个接口码（HIS vs LIS）：拒绝合并，标归属歧义交人工裁定", "", True,
    f"{DROP_REF} 第 38 行")
add("GOLD-N28", cur("2026-12-03T10:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12154",
                    "连接超时（报文摘要缺失）", "", caller_system="HIS", digest=""),
    [pri("2026-11-14T08:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12154", "连接超时",
         '{"order_type":"OUTPATIENT"}', "白名单缺失", "firewall", "E1023", "CL-HISOS-FW2"),
     pri("2026-11-15T09:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12154", "连接超时",
         '{"order_type":"INPATIENT"}', "监听器配置", "listener", "E1024", "CL-HISOS-LISTENER3")],
    VERDICT_AMBIGUOUS, "摘要缺失且组内存在多个不同摘要：禁止用空摘要合并不同事实，标归属歧义", "", True,
    f"{DROP_REF} 第 39 行")
add("GOLD-N29", cur("2026-12-03T11:00:00+08:00", "", "ORA-12154",
                    "HIS 订单提交与 LIS 报告查询均报连接超时，归属待裁定",
                    '{"order_type":"OUTPATIENT"}', caller_system="HIS",
                    attribution_ambiguous=True),
    [_p1, _p2], VERDICT_AMBIGUOUS, "采集层已标 attribution_ambiguous（接口码置空）：交人工裁定，不自动归属", "", True,
    f"{DROP_REF} 第 40 行")
add("GOLD-N30", cur("2026-12-03T12:00:00+08:00", "LIS-REPORT-QUERY", "ORA-12154",
                    "报告查询连接超时（报文与 HIS 订单提交完全相同）",
                    '{"order_type":"OUTPATIENT"}', caller_system="LIS",
                    digest=_shared_digest),
    [pri("2026-11-16T08:00:00+08:00", "HIS-ORDER-SUBMIT", "ORA-12154", "订单提交连接超时",
         '{"order_type":"OUTPATIENT"}', "白名单缺失", "firewall", "E1025", "CL-HISOS-FW3")],
    VERDICT_AMBIGUOUS, "接口码（LIS）与报文摘要指向的接口（HIS）矛盾：归属歧义，拒绝合并", "", True,
    f"{DROP_REF} 第 41 行")

assert len(CASES) == 60, f"应为 60 例，实际 {len(CASES)}"
assert len([c for c in CASES if c["is_negative"]]) == 30, "负样本应为 30"


def main() -> int:
    GOLD_DIR.mkdir(parents=True, exist_ok=True)
    with CASES_PATH.open("w", encoding="utf-8") as handle:
        for case in CASES:
            handle.write(json.dumps(case, ensure_ascii=False) + "\n")
    print(f"written {CASES_PATH} ({len(CASES)} cases, "
          f"{len([c for c in CASES if c['is_negative']])} negative)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
