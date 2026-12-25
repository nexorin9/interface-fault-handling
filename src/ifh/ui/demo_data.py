"""主窗口骨架用的内置演示数据。

**只给骨架看**：任务 3 搭的是容器与七态，不接真实采集与检索逻辑，
所以这里放一份固定的演示数据，让每个功能任务（任务 48 起）都有容器可填。

演示数据遵守两条红线：

- 不含患者可识别明细（无姓名 / 住院号 / 手机号 / 处方号），只有接口级字段；
- 不含具体批次号、效期一类的拟真标识，批次一律用「某日」这种占位写法。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List


@dataclass(frozen=True)
class DemoBatch:
    """左栏「采集批次」一行。"""

    batch_date: str
    source: str
    rows: int
    collected: int
    failures: int
    collect_state: str  # 已采到 / 采集中断 / 尚未采集
    note: str = ""


@dataclass(frozen=True)
class DemoCluster:
    """中栏「故障簇」一行（主角）。"""

    cluster_id: str
    cluster_name: str
    interface_code: str
    normalized_error_code: str
    recurrence_count: int
    last_seen_at: str
    state: str
    confidence: float


@dataclass(frozen=True)
class DemoConclusion:
    """右栏「处置依据卡」一条结论。

    `source_ref` + `source_line` 是点回原始记录的落点（R1）：依据卡每条结论
    都必须带这两个字段，缺出处的结论不得展示。
    """

    conclusion: str
    handled_by: str
    occurred_at: str
    source_ref: str
    source_line: int
    confidence: float
    recurrence_count: int
    receipt_id: str = ""


#: 左栏采集批次（含三种采集状态，状态灯与批次互相对应）
DEMO_BATCHES: List[DemoBatch] = [
    DemoBatch(
        batch_date="某日 08:12",
        source="投递目录 · 当日流水",
        rows=8,
        collected=8,
        failures=0,
        collect_state="已采到",
    ),
    DemoBatch(
        batch_date="某日 08:05",
        source="ESB 只读视图",
        rows=5,
        collected=5,
        failures=0,
        collect_state="已采到",
    ),
    DemoBatch(
        batch_date="前一批",
        source="投递目录 · 昨日流水",
        rows=12,
        collected=9,
        failures=3,
        collect_state="采集中断",
        note="3 行乱码不可解析，其余 9 行已入库",
    ),
    DemoBatch(
        batch_date="历史冷启动",
        source="工单导出 · 3–6 个月",
        rows=0,
        collected=0,
        failures=0,
        collect_state="尚未采集",
        note="历史工单尚未导入，本次检索不到更早的先例",
    ),
]

#: 中栏故障簇（主角）
DEMO_CLUSTERS: List[DemoCluster] = [
    DemoCluster(
        cluster_id="cluster-01",
        cluster_name="订单提交连接超时",
        interface_code="HIS-ORDER-SUBMIT",
        normalized_error_code="CONN_TIMEOUT",
        recurrence_count=3,
        last_seen_at="某日 08:11",
        state="待确认",
        confidence=0.91,
    ),
    DemoCluster(
        cluster_id="cluster-02",
        cluster_name="报告回传缺必填字段",
        interface_code="LIS-REPORT-PUSH",
        normalized_error_code="FIELD_MISSING",
        recurrence_count=1,
        last_seen_at="某日 08:09",
        state="待确认",
        confidence=0.84,
    ),
    DemoCluster(
        cluster_id="cluster-03",
        cluster_name="医保目录同步未接入",
        interface_code="INS-CATALOG-SYNC",
        normalized_error_code="UNKNOWN_VENDOR",
        recurrence_count=12,
        last_seen_at="某日 07:58",
        state="待确认",
        confidence=0.66,
    ),
    DemoCluster(
        cluster_id="cluster-04",
        cluster_name="病历导出锁等待超时",
        interface_code="EMR-REG-EXPORT",
        normalized_error_code="LOCK_TIMEOUT",
        recurrence_count=5,
        last_seen_at="某日 07:41",
        state="待确认",
        confidence=0.78,
    ),
    DemoCluster(
        cluster_id="cluster-05",
        cluster_name="影像调阅鉴权失败",
        interface_code="PACS-ORDER-QUERY",
        normalized_error_code="AUTH_FAILED",
        recurrence_count=2,
        last_seen_at="某日 07:30",
        state="待确认",
        confidence=0.72,
    ),
]

#: 右栏处置依据卡（每条结论都带出处行号）
DEMO_CONCLUSIONS: List[DemoConclusion] = [
    DemoConclusion(
        conclusion="补齐接口码字典里的「重试次数」字段后恢复，重试上限由 0 调为 3。",
        handled_by="工号 E-1024",
        occurred_at="某月 28日 14:22",
        source_ref="esb_error_2026-10.csv",
        source_line=42,
        confidence=0.91,
        recurrence_count=3,
        receipt_id="回执 ITSM-2026-1187",
    ),
    DemoConclusion(
        conclusion="厂商回执里字段名是「错误描述」不是「错误信息」，两侧字段映射表漏配。",
        handled_by="工号 E-1073",
        occurred_at="某月 21日 09:47",
        source_ref="esb_error_2026-10.csv",
        source_line=118,
        confidence=0.86,
        recurrence_count=1,
    ),
    DemoConclusion(
        conclusion="医保前置机窗口期调整，目录同步改到窗口外再跑一次即可。",
        handled_by="工号 E-1024",
        occurred_at="某月 19日 16:03",
        source_ref="esb_error_2026-09.csv",
        source_line=77,
        confidence=0.66,
        recurrence_count=12,
    ),
]

#: 空态：给下一步动作，不是一句「暂无数据」
EMPTY_STATE_TEXT = (
    "今天还没有错误流水落盘。\n"
    "下一步：把当日 ESB 错误流水放进投递目录，或点「立即采集」跑一次。"
)
EMPTY_STATE_ACTION = "去投递目录放当日流水 · 或点「立即采集」"

#: 错态：给错误码 + 重试入口（错误码来自任务 53 的稳定错误码表）
ERROR_STATE_CODE = "COLLECT_TIMEOUT"
ERROR_STATE_TEXT = (
    "采集失败：ESB 只读视图连接超时（30s）· 错误码 COLLECT_TIMEOUT\n"
    "本轮 0 条 ≠ 今天没有故障，重试或改看投递目录里的流水。"
)
ERROR_STATE_ACTION = "重试采集"

#: 加载态：超过 400ms 的操作必须给反馈，超过 2s 给进度条
LOADING_STATE_TEXT = "正在采集投递目录里的当日流水…"
LOADING_STATE_DETAIL = "已读 5 行 · 解析中"


def clusters_for_state(state: str) -> List[DemoCluster]:
    """按界面状态取演示数据。

    - `empty`  → 空表
    - `loading` → 空表 + 进度条（骨架屏的表格留白由界面负责）
    - 其余 → 满表
    """
    if state in {"empty", "loading"}:
        return []
    return list(DEMO_CLUSTERS)
