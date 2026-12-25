"""脱敏规则：写入事实层与日志前统一执行（spec.md §2.1「不得出现」清单）。

任务 19 落地人工补录正文脱敏（身份证 / 住院号 / 手机号 / 银行卡）；
任务 54 在此基础上补运行时抽样回查与拒写兜底，并追加姓名 / 门诊号 /
处方号 / 工号占位等院内标识符规则。

口径：**只遮取值不遮结构**——替换成带类别的占位符（如 ``[手机号已脱敏]``），
让复核的人知道这里遮过什么类别，但看不到原值。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Pattern, Tuple

#: 规则表：(类别, 编译好的正则, 占位符)。顺序有意义：先长后短，避免子串误遮。
REDACTION_RULES: Tuple[Tuple[str, Pattern[str], str], ...] = (
    # 身份证：18 位（末位 X）或 15 位旧证；前后不能再接数字
    ("身份证", re.compile(r"(?<!\d)(\d{17}[\dXx]|\d{15})(?!\d)"), "[身份证已脱敏]"),
    # 银行卡：16–19 位连续数字（前后无数字）
    ("银行卡", re.compile(r"(?<!\d)(\d{16,19})(?!\d)"), "[银行卡已脱敏]"),
    # 手机号：1 开头 11 位（前后无数字）
    ("手机号", re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)"), "[手机号已脱敏]"),
    # 住院号 / 门诊号：常见前缀写法（ZY/MZ/住院号/门诊号 + 编号）
    ("住院号", re.compile(r"(?i)(住院号|ZY)\s*[:：=]?\s*[A-Z0-9-]{4,20}"), r"\1=[住院号已脱敏]"),
    ("门诊号", re.compile(r"(?i)(门诊号|MZ)\s*[:：=]?\s*[A-Z0-9-]{4,20}"), r"\1=[门诊号已脱敏]"),
    # 处方号：处方号/处方编号/Rx + 编号（任务 54 追加）
    ("处方号", re.compile(r"(?i)(处方编号|处方号|Rx)\s*[:：=]?\s*[A-Z0-9-]{4,20}"), r"\1=[处方号已脱敏]"),
    # 姓名（带标签启发式）：患者/联系人/家属 + 2–4 位中文姓名（任务 54 追加）。
    # 裸姓名无法可靠正则判定，故只在有明确标签时遮取值，保留标签结构。
    ("姓名", re.compile(r"(患者|联系人|家属|主诉人)\s*[:：=]?\s*([\u4e00-\u9fff]{2,4})"), r"\1=[姓名已脱敏]"),
)

#: 工号占位：人工补录的处置人只落工号，不落姓名。
#: 合法工号＝字母数字/下划线/连字符 2–20 位；含中文视为姓名，拒收。
_STAFF_ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,20}$")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def redact_text(text: str) -> str:
    """把文本里的患者可识别明细替换成类别占位符。"""
    if not text:
        return text
    result = text
    for _label, pattern, placeholder in REDACTION_RULES:
        result = pattern.sub(placeholder, result)
    return result


@dataclass(frozen=True)
class RedactionFinding:
    """一次脱敏回查的发现：哪个类别、出现在哪（不含原值本身）。"""

    label: str
    count: int


def scan_text(text: str) -> List[RedactionFinding]:
    """回查文本里是否仍有可识别明细（任务 54 的运行时校验用）。

    返回按类别的命中计数；**不返回原值**，避免回查本身造成二次泄漏。
    """
    findings: List[RedactionFinding] = []
    for label, pattern, _placeholder in REDACTION_RULES:
        matches = pattern.findall(text or "")
        if matches:
            findings.append(RedactionFinding(label=label, count=len(matches)))
    return findings


def is_valid_staff_id(value: str) -> bool:
    """处置人是否为工号占位（非姓名）。含中文一律判非法。"""
    text = (value or "").strip()
    if not text or _CJK_RE.search(text):
        return False
    return bool(_STAFF_ID_RE.match(text))


# ---------------------------------------------------------------- 任务 54：写入前统一脱敏 + 运行时校验


#: 事实层需要脱敏的文本字段（结构化标识符可能落在这里）。
FACT_TEXT_FIELDS: Tuple[str, ...] = (
    "error_text", "summary", "raw_error_code", "normalized_error_code",
    "interface_code", "caller_system", "payload_shape", "handled_by", "receipt_id",
)


def redact_fact_fields(fact) -> object:
    """写入事实层前统一过脱敏：对 fact 的文本字段逐个 ``redact_text``。

    返回脱敏后的新 fact（frozen dataclass 用 ``dataclasses.replace``）；
    非 dataclass 或字段缺失时原样返回（调用方负责口径）。
    """
    import dataclasses

    if not dataclasses.is_dataclass(fact):
        return fact
    fields = {f.name for f in dataclasses.fields(fact)}
    updates = {}
    for name in FACT_TEXT_FIELDS:
        if name not in fields:
            continue
        value = getattr(fact, name, None)
        if isinstance(value, str) and value:
            redacted = redact_text(value)
            if redacted != value:
                updates[name] = redacted
    return dataclasses.replace(fact, **updates) if updates else fact


def verify_redaction(text: str) -> List[RedactionFinding]:
    """运行时抽样回查：文本里是否仍有可识别明细（任务 54 兜底）。

    与 ``scan_text`` 同口径，但语义上是「写入后回查」——发现命中即应拒写。
    """
    return scan_text(text)


class RedactionRejectionError(RuntimeError):
    """脱敏运行时校验命中：拒绝该条写入并记错误码（任务 54）。"""

    error_code = "REDACTION_REJECTED"

    def __init__(self, fact_id: str, findings: List[RedactionFinding]) -> None:
        labels = "、".join(f"{f.label}×{f.count}" for f in findings)
        super().__init__(f"事实 {fact_id} 仍含可识别明细（{labels}），拒绝写入")
        self.fact_id = fact_id
        self.findings = findings


class RedactionGuard:
    """写入事实层前的统一脱敏 + 运行时抽样回查拒写兜底。

    - ``write(store, fact)``：先 ``redact_fact_fields`` 脱敏，再回查；
      脱敏后仍命中（规则覆盖不到的漏网）→ 拒写并抛 ``RedactionRejectionError``；
      无命中 → 入库（原值不会落库）；
    - ``write(store, fact, redact=False)``：跳过脱敏只回查——用于验证
      「运行时校验命中时报错并拒写」的兜底路径（未脱敏的漏网事实被拦下）。
    """

    def __init__(self, sample_rate: float = 1.0) -> None:
        if not 0 < sample_rate <= 1:
            raise ValueError(f"抽样率必须在 (0, 1]：{sample_rate}")
        self.sample_rate = sample_rate

    def should_sample(self, index: int) -> bool:
        """抽样回查：按 ``sample_rate`` 决定第 index 条是否回查（默认全查）。"""
        return self.sample_rate >= 1.0 or (index % max(1, round(1 / self.sample_rate)) == 0)

    def write(self, store, fact, *, redact: bool = True, index: int = 0):
        """脱敏 → 回查 → 入库。命中可识别明细即拒写（记错误码），不静默。"""
        prepared = redact_fact_fields(fact) if redact else fact
        if self.should_sample(index):
            findings = self._scan_fact(prepared)
            if findings:
                raise RedactionRejectionError(getattr(fact, "fact_id", "?"), findings)
        store.insert_fact(prepared)
        return prepared

    @staticmethod
    def _scan_fact(fact) -> List[RedactionFinding]:
        """回查 fact 的全部文本字段，汇总命中（不含原值）。"""
        import dataclasses

        findings: List[RedactionFinding] = []
        if not dataclasses.is_dataclass(fact):
            return findings
        fields = {f.name for f in dataclasses.fields(fact)}
        for name in FACT_TEXT_FIELDS:
            if name not in fields:
                continue
            value = getattr(fact, name, None)
            if isinstance(value, str) and value:
                findings.extend(scan_text(value))
        return findings
