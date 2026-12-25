"""生成任务 4 测试夹具：tests/samples/drop_normal_8rows.csv（UTF-8 BOM + CRLF，8 行正常数据）。"""
import io
from pathlib import Path

HEADER = ["日志时间", "接口编码", "调用方系统", "错误码", "错误描述", "请求报文", "批次号"]
ROWS = [
    ["2026-12-01T08:00:01+08:00", "HIS-ORDER-SUBMIT", "HIS", "ORA-12154",
     "调用订单提交接口时数据库连接超时", '{"order_type":"OUTPATIENT"}', "ESB-20261201"],
    ["2026-12-01T08:05:12+08:00", "HIS-ORDER-SUBMIT", "HIS", "ORA-12154",
     "订单提交接口数据库连接超时，等待 30 秒后仍未获得连接", '{"order_type":"INPATIENT"}', "ESB-20261201"],
    ["2026-12-01T09:10:03+08:00", "LIS-REPORT-QUERY", "LIS", "",
     "检验报告回传缺少必填字段 reportType，无法写入索引", '{"report_type":"LAB"}', "ESB-20261201"],
    ["2026-12-01T10:00:44+08:00", "EMR-DOC-SUBMIT", "电子病历", "HTTP_502",
     "Bad Gateway: upstream returned an invalid response", '{"doc_id":"D-1"}', "ESB-20261201"],
    ["2026-12-01T11:20:18+08:00", "HIS-ORDER-SUBMIT", "HIS", "ORA-01017",
     "用户名/口令无效，请核对只读服务账号口令轮换记录", '{"order_type":"OUTPATIENT"}', "ESB-20261201"],
    ["2026-12-01T13:40:55+08:00", "RIS-IMAGE-UPLOAD", "影像", "SocketTimeoutException",
     "影像上传连接池耗尽，获取连接等待超时", '{"study_id":"S-9"}', "ESB-20261201"],
    ["2026-12-01T15:02:31+08:00", "LIS-REPORT-QUERY", "LIS", "ORA-00020",
     "最大连接数已达到，请释放会话后重试", '{"report_type":"RADILOGY"}', "ESB-20261201"],
    ["2026-12-01T16:33:09+08:00", "EMR-DOC-SUBMIT", "电子病历", "",
     "病历提交接口锁等待超时，事务回滚", '{"doc_id":"D-2"}', "ESB-20261201"],
]

out = Path(__file__).resolve().parent.parent / "tests" / "samples" / "drop_normal_8rows.csv"
buf = io.BytesIO()
for row in [HEADER] + ROWS:
    assert len(row) == len(HEADER), row
    buf.write((",".join(row) + "\r\n").encode("utf-8"))
out.write_bytes(b"\xef\xbb\xbf" + buf.getvalue())
print("written", out, out.stat().st_size, "bytes")