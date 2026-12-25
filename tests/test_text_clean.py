"""任务 23：半结构化错误文案清洗测试。

三类样例（HTML 错误页 / 堆栈片段 / 中文长句）各产出规范化文本且保留原文偏移，
GB18030 兜底生效，不可解析标错误码。
"""

from __future__ import annotations

import pytest

from ifh.engine.clean import (
    FORM_CHINESE,
    FORM_HTML,
    FORM_STACK,
    clean_error_text,
)

HTML_SAMPLE = (
    "<html><head><title>502 Bad Gateway</title></head>"
    "<body><h1>502 Bad Gateway</h1>"
    "<p>nginx upstream timed out, trace id 8f21c0a4</p>"
    "<script>var err = 'internal';</script>"
    "</body></html>"
)

STACK_SAMPLE = (
    "java.sql.SQLException: ORA-00020: maximum number of processes exceeded\n"
    "\tat com.hospital.esb.OrderService.submit(OrderService.java:118)\n"
    "\tat java.base/java.util.concurrent.FutureTask.run(FutureTask.java:264)\n"
    "\tat org.springframework.web.servlet.mvc.method.invoke(MvcMethod.java:1)\n"
)

CHINESE_SAMPLE = "【错误】系统提示：Trace ID: abc123def 调用订单提交接口时数据库连接超时，等待３０秒后仍未获得连接"


def test_html_error_page_cleaned_with_marks_and_offsets():
    """HTML 错误页：去标签取可见文本，保留异常类型标记与脚本块计数，偏移可回指。"""
    result = clean_error_text(HTML_SAMPLE)
    assert result.form == FORM_HTML
    assert not result.unparseable
    # 可见文本不含标签
    assert "<" not in result.normalized_text and ">" not in result.normalized_text
    assert "502 Bad Gateway" in result.normalized_text
    assert "nginx upstream timed out" in result.normalized_text
    # 脚本块计数保留（存在性标记）
    assert result.script_blocks == 1
    # 异常标记片段带原文偏移，且切回原文一致
    mark_frags = [f for f in result.fragments if f.kind == "exception_mark"]
    assert mark_frags, "应保留异常类型标记片段"
    for fragment in mark_frags:
        assert HTML_SAMPLE[fragment.start:fragment.end] == fragment.text
    assert any("502" in f.text for f in mark_frags)


def test_stack_fragment_parsed_into_key_parts():
    """堆栈片段：提取异常类型行、首个应用帧（避开 JDK/容器帧）、SQL 错误码。"""
    result = clean_error_text(STACK_SAMPLE)
    assert result.form == FORM_STACK
    assert result.exception_type == "java.sql.SQLException"
    assert result.sql_error_code == "ORA-00020"
    # 首个应用帧是 com.hospital.*，不是 java.base / org.springframework
    assert result.app_frame.startswith("at com.hospital.esb.OrderService.submit")
    assert "FutureTask" not in result.app_frame
    assert "MvcMethod" not in result.app_frame
    # 规范化文本含关键行
    assert "ORA-00020" in result.normalized_text
    assert "OrderService.java:118" in result.normalized_text
    # 片段偏移回指原文
    for fragment in result.fragments:
        assert STACK_SAMPLE[fragment.start:fragment.end] == fragment.text


def test_chinese_long_sentence_normalized():
    """中文长句：噪声前缀剥离（留偏移）+ 全角半角统一 + 空白折叠。"""
    result = clean_error_text(CHINESE_SAMPLE)
    assert result.form == FORM_CHINESE
    # 噪声前缀被剥离且保留原文偏移
    noise = [f for f in result.fragments if f.kind == "noise_prefix"]
    assert len(noise) >= 2, "【错误】/系统提示/Trace ID 应被剥离"
    for fragment in noise:
        assert CHINESE_SAMPLE[fragment.start:fragment.end] == fragment.text
    # 规范化文本：全角逗号与全角数字统一为半角，无噪声前缀
    assert not result.normalized_text.startswith("【")
    assert "Trace ID" not in result.normalized_text
    assert "３０" not in result.normalized_text and "30秒" in result.normalized_text
    assert "，" not in result.normalized_text and "," in result.normalized_text
    assert "调用订单提交接口时数据库连接超时" in result.normalized_text


def test_gb18030_fallback_decodes_rare_chars():
    """编码兜底：UTF-8 失败按 GB18030 再试，生僻字不丢。"""
    raw = "接口呇犇𠮷报错：连接被重置".encode("gb18030")
    result = clean_error_text(raw)
    assert not result.unparseable
    assert result.encoding == "gb18030"
    assert "𠮷" in result.normalized_text
    assert "犇" in result.normalized_text


def test_undecodable_bytes_marked_unparseable():
    """仍失败：标「不可解析」并给稳定错误码（计入失败清单由调用方完成）。"""
    result = clean_error_text(b"\xff\xfe\x89\x20 garbage")
    assert result.unparseable
    assert result.failure_code == "ROW_UNDECODABLE"
    assert result.normalized_text == ""


def test_empty_text_marked_unparseable():
    """空文案：标不可解析，不产空规范化文本混进抽取。"""
    result = clean_error_text("   ")
    assert result.unparseable
    assert result.failure_code == "TEXT_EMPTY"


def test_plain_text_passthrough():
    """纯文本（无 HTML/堆栈特征、无中文）：空白折叠后原样规范化。"""
    result = clean_error_text("upstream   returned\tinvalid response")
    assert result.normalized_text == "upstream returned invalid response"
    assert not result.unparseable


def test_fragment_offsets_always_verifiable():
    """回指纪律：任何形态下，片段的 [start, end) 切回原文都等于片段文本。"""
    for sample in (HTML_SAMPLE, STACK_SAMPLE, CHINESE_SAMPLE):
        result = clean_error_text(sample)
        for fragment in result.fragments:
            assert 0 <= fragment.start < fragment.end <= len(sample)
            assert sample[fragment.start:fragment.end] == fragment.text, \
                f"片段 {fragment.kind} 偏移与原文不符"