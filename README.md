# 接口故障处置系统

> 信息科接口对接岗把当天的 ESB / 厂商接口错误流水放进投递目录，20 秒内拿到一张带出处的处置依据卡——「上次这类错是怎么修的、出处在第几行、是不是又复发」，人工逐条勾选确认后一次写回院内 ITSM 拿回执号。

接口故障处置系统面向医院信息科的**接口对接岗**。当天 ESB、网关、厂商接口报了一堆错，接口岗现在的做法是翻 3–5 张历史工单、问 1–2 位老同事、手工比对报文、再把结论手抄进新工单，整套下来约 40 分钟，还容易抄错出处。

本工具把这段活接管过来：

- 错误流水进来后，程序抽取成**带出处的故障事实**（哪个接口、什么错、报文摘要、原始记录第几行）；
- 检索历史处置先例，按**接口码 + 标准化错误码**把同类问题聚成故障簇；
- 每个故障簇给出一张**处置依据卡**：结论、处置人、时间、复发次数、出处行号；
- 接口岗在窗口里逐条勾选确认后，**一次幂等写回院内 ITSM** 拿回执号；同一批流水再投一次不会产生第二张单；
- 本次处置以**新事实**追加进库（只增不改），下次同类报错立刻能被检索命中。

---

## 适用场景 / 目标岗位

| 岗位 | 什么时候用 | 得到什么 |
|------|------------|----------|
| 信息科接口对接岗 | 早上到岗看到 ESB / 网关报了一批接口错误，要判断是不是老问题、怎么修 | 一张依据卡：这个错以前出现过几次、上次怎么处理的、结论出自原始记录第几行；确认后拿回执号 |
| 临床科室联络人 | 科室说业务中断了，想知道是不是接口问题、影响哪条流程 | 被指派故障簇的影响面与已登记的工单号，不改任何状态 |
| 厂商工程师 | 处置结论只留在群消息或邮件里，下次没人记得 | 补录一条带出处的处置事实，下次同类报错能被直接检索到 |
| 信息科主管 | 周度复核处置质量，想看依据是否站得住 | 按处置人、接口、出处出处的复核清单，可导出成台账 |

> 使用频率：事件驱动，每周 2–5 次。
> 省下的步骤：翻历史工单 → 问老同事 → 手工比对报文 → 手抄结论进工单，共 4 步约 40 分钟；本工具出卡在 20 秒内（实测耗时见「验收与自检」）。

---

## 能力要点

- **给每条错误一个能点回去的出处**：事实里带来源文件名与物理行号，依据卡上每条结论都能回到原始记录那一行核对，不用再凭记忆复述。
- **认得出「又犯了」**：同一接口 + 同一标准化错误码出现过几次、首次与最近一次分别是什么时候，直接写在卡片上。
- **脏流水不丢**：编码坏掉、缺列、只有半截的行会被明确标成「不可解析」并计入失败计数，不会被悄悄扔掉，也不会把整批流水打废。
- **重复投递不重复建单**：同一份报文在同一时刻被重投会去重；同一份报文在不同时间再次出现算复发，两条都留。
- **模型不可用也不停摆**：抽不出根因时降级为精确错误码匹配并明示「本次未用模型」，写回按钮禁用，状态不会被误推进。
- **人工确认才写回**：模型与程序都只出候选结论；未逐条勾选前写回按钮禁用，此时零出站调用。

---

## 快速开始

### 依赖

- Python ≥ 3.10（开发与验证环境实测 3.10.20）
- 本轮竖切只用 Python 标准库，`pip install -r requirements.txt` 可离线完成
- 后续模块会引入 PySide6（桌面窗口）、requests（ITSM 出站）、openpyxl（xlsx 投递）、oracledb（Oracle 只读视图），见 `requirements.txt` 注释

### 安装

```bash
cd interface-fault-handling
python3 -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
pip install -e . --no-deps                                 # 让 python -m ifh.cli 可用
```

### 配置

凭据一律从**环境变量**读，不写进代码、不写进日志。竖切阶段（读本地投递文件）不需要任何凭据；接入院内系统时按下表补齐：

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `ESB_DB_DSN` | 空 | Oracle 只读视图连接串（视图 `v_esb_interface_error_log`） |
| `ESB_DB_USER` | 空 | 只读账号名（如 `ESB_RO`，仅 SELECT 权限） |
| `ESB_DB_PASSWORD` | 空 | 只读账号口令；不写日志、不进审计表 |
| `ITSM_BASE_URL` | 空 | 院内 ITSM 基址，写回地址为 `{ITSM_BASE_URL}/api/v1/incidents` |
| `ITSM_TOKEN` | 空 | ITSM 访问令牌，作为 `Authorization: Bearer` 发送 |
| `MODEL_BASE_URL` | 空 | 模型服务基址（OpenAI 兼容协议，院内 MaaS 与云服务共用同一配置面） |
| `MODEL_API_KEY` | 空 | 模型服务密钥 |
| `MODEL_NAME` | 空 | 模型名 |
| `MODEL_TIMEOUT_S` | `30` | 模型总超时秒数 |

### 构建与验证

```bash
python -m pytest tests/ -q          # 跑全量测试（当前 546 条，含竖切自检/金标准/UI/写回/冷启动导入）
python -m ifh.cli slice --source tests/samples/esb_error_2026-11.csv --out out/ --interface HIS-ORDER-SUBMIT
```

第二条命令会打印一行摘要：`采集条数 N · 失败行 N · 去重 N · 命中先例 N · 依据卡 N · 耗时 X.XXs`，
并在 `out/` 下留下三个可核对产物。

### 主命令速查

```bash
# 从投递目录采集当日错误流水 → out/fault_facts.jsonl + 失败清单 + 运行摘要
python -m ifh.cli collect --source tests/samples/esb_error_2026-11.csv --out out/

# 检索历史处置先例 → out/evidence_cards.json（每条结论带出处行号）
python -m ifh.cli search --interface HIS-ORDER-SUBMIT --top-k 5

# 一条命令跑通采集 + 检索并打印摘要行（竖切自检用）
python -m ifh.cli slice --source tests/samples/esb_error_2026-11.csv --out out/ --interface HIS-ORDER-SUBMIT

# 机器读：stdout 输出统一 JSON 信封（status / command / duration_ms / count / data）
python -m ifh.cli --json search --interface HIS-ORDER-SUBMIT --top-k 5

# 凭据位自检（输出各凭据位可用 / 缺失 / 失效）
python -m ifh.cli doctor
```

---

## 命令 / API / 配置说明

### 关键配置项

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `--source` | 无（必填） | 投递目录里的流水文件路径；`collect` / `slice` 必填 |
| `--out` | `out` | 产物目录；事实、失败清单、依据卡都落这里 |
| `--interface` | 空 | 过滤面：接口码，如 `HIS-ORDER-SUBMIT` |
| `--error-code` | 空 | 过滤面：院内标准化错误码，如 `CONN_TIMEOUT` |
| `--keyword` | 空 | 过滤面：关键词（中文按字、英文按词匹配） |
| `--batch` | 空 | 过滤面：批次日期，如 `2026-11-20` |
| `--top-k` | `5` | 返回条数 |
| `--json` | 关 | stdout 输出统一 JSON 信封，进度与告警走 stderr |

### CLI 子命令 / 接口端点

| 命令或路径 | 用途 | 关键参数 |
|------------|------|----------|
| `python -m ifh.cli collect` | 投递目录流水 → 故障事实（只增不改） | `--source`、`--out`、`--interface` |
| `python -m ifh.cli search` | 检索历史先例 → 处置依据卡 | `--facts`、`--interface`、`--error-code`、`--keyword`、`--batch`、`--top-k` |
| `python -m ifh.cli slice` | 采集 + 检索一次跑完，打印摘要行 | `--source`、`--out`、`--interface`、`--keyword`、`--top-k` |
| `python -m ifh.cli doctor` | 凭据位与运行环境自检（可用/缺失/无效）+ collect→search 端到端自检 | `--out`、`--drop-dir`；写回凭据缺失不阻断，核心自检失败才退出码非 0 |
| `python -m ifh.cli import` | 历史工单冷启动导入（xlsx/csv，容忍列名变体，幂等去重） | `--file`、`--out`、`--batch-date`、`--resume`（分片断点续跑）、`--shard-size` |
| `python -m ifh.cli export` | 处置台账导出（csv/xlsx，逐行带出处列，内容脱敏） | `--facts`、`--out`、`--format`、`--output`、四过滤面、`--top-k` |
| `POST {ITSM_BASE_URL}/api/v1/incidents` | 人工确认后写回院内 ITSM（真实出站） | `Authorization: Bearer $ITSM_TOKEN`、`Idempotency-Key` 头、11 个 body 字段；凭据只从环境变量读，缺失启动即报错给指引 |

### 错误与降级

| 场景 | 表现 | 处理方式 |
|------|------|----------|
| 投递文件不存在 | `SOURCE_NOT_FOUND` | 命令退出码 2，stdout 给 JSON 信封，不静默跳过 |
| 表头缺必填列 | `COLUMN_MISSING`，报出缺哪几列与实际表头 | 硬失败，不补默认值 |
| 单行编码坏掉 | `ROW_UNDECODABLE`，该行标「不可解析」 | 计入失败计数，其余行照收（整批不报废） |
| 单行缺列 | `ROW_FIELD_MISSING`，报出该行列数与表头列数 | 计入失败计数，不补默认值 |
| 厂商错误码未收录 | 标准化状态「未知厂商码」，保留原码 | 进别名表待人工补录清单，人工补录，不猜语义 |
| 错误码为空 | 从错误文案派生，状态「由文案派生」 | 派生不出时同样走「未知厂商码」 |
| 模型不可达 | 顶部黄条「已降级为精确错误码匹配」 | 写回按钮禁用并说明原因，状态不推进（任务 51 落地，`test_status_light.py` 断言） |
| ITSM 写回超时/限流/5xx | 稳定错误码 `ITSM_TIMEOUT`/`ITSM_RATE_LIMITED`/`ITSM_SERVER_ERROR` | 指数退避重试 ≤2 次（重投带原幂等键），失败落操作账（任务 47） |
| ITSM 未返回回执号 | `ITSM_NO_RECEIPT`，不凭本地状态假装已登记 | 去重表落失败态，允许同键重试（任务 11/47） |
| 幂等键在途/异指纹 | `IDEMPOTENCY_409_IN_FLIGHT` / `IDEMPOTENCY_422_FINGERPRINT` | 在途拒重复提交；异指纹报 422 交人工复核，不自动重投（任务 45） |
| 检索无命中 | 「首次出现 · 无先例」 | 不套用旧结论，请按厂商文档处理并人工登记 |

### 对接现有系统

- **入站（三种真实取数形态，产出同一个内部结构）**：Oracle 只读视图 `v_esb_interface_error_log`（只读账号 `ESB_RO`，仅 SELECT）、投递目录 CSV / xlsx、正式接口 / 前置机回执。凭据从 `ESB_DB_*` 环境变量读；视图不存在、列改名、编码非 UTF-8、只读账号无权限都各有稳定错误码。
- **出站（写回院内 ITSM）**：`POST {ITSM_BASE_URL}/api/v1/incidents`，`Authorization: Bearer $ITSM_TOKEN`，带 `Idempotency-Key` 头；body 字段为 `title / interface_code / normalized_error_code / payload_digest / first_seen_at / last_seen_at / recurrence_count / prior_handling[] / evidence_refs[] / resolution_draft / submitted_by`。凭据缺失时启动即报错并给出配置指引，不静默跳过。
- **干跑与脱敏替身**：本地样例文件（`tests/samples/`）只用于测试数据层；真实对接以院内只读视图、投递目录与 ITSM 端点为准。

---

## 典型场景

### 场景 1：接口岗早上到岗处理 ESB 报错

1. 网关把当日错误流水落到投递目录 `drop/esb_error_2026-11-20.csv`；
2. 接口岗跑一次采集，得到带出处的故障事实（乱码行与缺列行被明确标出并计数）；
3. 点开某个故障簇，看依据卡：同类错误已复发 3 次，最近一次是 11-20 14:47，结论出自原始记录第 4 行；
4. 逐条勾选确认后写回 ITSM，拿回执号——写回是真实出站（`POST /api/v1/incidents`，带 `Idempotency-Key` 头），未勾选时写回按钮禁用、出站调用计数为 0；回执号落事实层后该次处置成为下一轮检索的先例（任务 11/46/47）。

```bash
python -m ifh.cli collect --source drop/esb_error_2026-11-20.csv --out out/
python -m ifh.cli search --interface HIS-ORDER-SUBMIT --top-k 5
```

### 场景 2：厂商工程师补录一条处置结论

1. 处置结论只在群消息里，工程师把结论正文与出处（工单号 / 群消息编号 / 厂商邮件）补录进来；
2. 补录必须带出处：出处缺失的记录标为「不可用于出卡」，只在内部检索可见；
3. 补录后这条结论与自动采集的事实写进同一张事实表（只增不改），下次同类报错能被检索命中（任务 32/33）。

```bash
# 冷启动导入入口（历史工单 → 事实层；容忍列名变体，缺出处行跳过并计数，幂等去重）
python -m ifh.cli import --file drop/工单导出.xlsx --out out/
# 中断后续跑（分片进度落 settings 表，已导片不重复处理）
python -m ifh.cli import --file drop/工单导出.xlsx --out out/ --resume --shard-size 50
```

### 场景 3：主管周度复核处置质量

1. 按处置人、接口、出处导出复核台账；
2. 台账每行带出处行号，可逐条点回原始记录；
3. 缺出处的结论不进台账，而是单列为「不可用结论数」（依据卡组装阶段即剔除并计数，任务 40/42）。

```bash
# 台账导出（全量先例 → csv/xlsx，逐行带出处列，内容脱敏；缺出处结论不进台账）
python -m ifh.cli export --facts out/fault_facts.jsonl --format xlsx --output out/处置台账-2026W47.xlsx
```

---

## 输出样例

### 故障事实（`out/fault_facts.jsonl`，每行一条）

```json
{
  "fact_id": "fact-9713d6c3cf50",
  "interface_code": "HIS-ORDER-SUBMIT",
  "raw_error_code": "ORA-12154",
  "normalized_error_code": "CONN_TIMEOUT",
  "normalize_status": "精确命中",
  "payload_digest": "9713d6c3cf5070f2",
  "payload_shape": "dept_code,order_type,visit_seq",
  "source_ref": "esb_error_2026-11.csv",
  "source_line": 4,
  "event_time": "2026-11-20T14:47:02+08:00",
  "fault_kind": "连接类",
  "state": "采集"
}
```

### 处置依据卡（`out/evidence_cards.json`）

```json
{
  "interface_code": "HIS-ORDER-SUBMIT",
  "normalized_error_code": "CONN_TIMEOUT",
  "summary": "该接口该错误已复发 3 次，最近一次 2026-11-20T14:47:02+08:00",
  "recurrence_count": 3,
  "conclusions": [
    {
      "fact_id": "fact-9713d6c3cf50",
      "conclusion": "同类错误第 3 次出现：订单提交接口数据库连接超时，等待 30 秒后仍未获得连接。",
      "handled_by": "工号-待登记",
      "occurred_at": "2026-11-20T14:47:02+08:00",
      "source_ref": "esb_error_2026-11.csv",
      "source_line": 4,
      "confidence": 0.5,
      "recurrence_count": 3
    }
  ]
}
```

### 失败清单（`out/collect_failures.jsonl`）

```json
{
  "error_code": "ROW_UNDECODABLE",
  "message": "该行编码无法识别（既非 UTF-8 也非 GB18030），标为不可解析",
  "source_ref": "esb_error_2026-11.csv",
  "source_line": 10,
  "parse_status": "不可解析"
}
```

---

## 概念 / 实测对照

### 视觉目标

`docs/concepts/` 存放结构化视觉目标卡（起始态 / 首个可用瞬间 / 成形态），描述主屏三栏布局、配色令牌与信息层级。本项目不生成概念图，避免用效果图冒充实测证据。

### 实测证据

`docs/screenshots/` 存放真实运行截图（由 `scripts/capture_screenshots.py` 在目标环境离屏渲染真实 Qt 窗口、并真跑 CLI 捕获得到，**非设计稿、非概念图**）。截图前置条件：金标准回归全绿（`reports/gold-matrix.json` 的 `thresholds_passed=true`，precision/recall=1.0、negative_misattachment=0.0）。

主屏四态（桌面主窗口，三栏布局：采集批次 / 故障簇表格 / 处置依据卡）：

![主屏满数据：左栏采集批次与状态灯、中栏故障簇表格（真实检索结果）、右栏处置依据卡（每条带出处行号）](docs/screenshots/01-main.png)

![空态：今天还没有可检索的故障簇，给「去投递目录放当日流水」下一步动作](docs/screenshots/02-empty.png)

![错态：采集中断给错误码 COLLECT_TIMEOUT 与重试入口，不出现「首次出现」文案（没采到 ≠ 没发生）](docs/screenshots/03-error.png)

![加载态：骨架屏占位块（不用转圈 spinner），状态灯「采集中」](docs/screenshots/04-loading.png)

终端会话真跑捕获（`collect → search → run-summary` 的真实 stdout，脱敏样例数据）：

![终端会话：采集 8 条 · 检索命中先例 3 · 运行摘要各步骤条数/失败/耗时](docs/screenshots/05-terminal-session.txt)

导出报告片段（`out/evidence_cards.json` 渲染的处置依据卡台账，每条结论带出处行号、内容已脱敏）：

![导出报告：3 张依据卡，含「复发 N 次」「首次出现 · 无先例」与「本次未用模型」标注](docs/screenshots/06-export-report.txt)

令牌层样张（核对配色/字号/七态/圆角是否真生效——界面若还是 Qt 默认皮，说明样式表没被应用）：

![令牌层样张（浅色）：按钮七态、状态徽标、空态、降级黄条与错态横幅](docs/screenshots/theme-gallery-light.png)

![令牌层样张（深色）：同一套令牌的深色模式](docs/screenshots/theme-gallery-dark.png)

> **诚实标注（概念 vs 实测的差距）**：`docs/concepts/` 是**视觉目标**（想做到的样子：完整三栏桌面窗口的结构化目标卡），`docs/screenshots/` 是**实测证据**（真跑出来的样子）。两者必然有差距，本项目不回避：
>
> 1. 截图在 **Qt 离屏环境**（`QT_QPA_PLATFORM=offscreen`）渲染，字体回退到系统等宽/无衬线栈，**中文字形与行高可能与目标环境的真实桌面渲染有细微差异**；
> 2. 主屏满数据截图接的是**脱敏样例语料**（`tests/samples/drop_normal_8rows.csv`，8 条事实聚出 3 张依据卡），**不是真实院内 10²–10³ 条/日的批次密度**——真实数据下表格行数、分页与依据卡数量会显著更多；
> 3. 目标卡描述的是**最终成形态**（含托盘常驻、后台 worker、每日简报的完整工作流），当前实测覆盖**界面四态 + CLI 端到端**，托盘/worker/简报的行为由 `tests/test_tray_worker.py` 断言而非截图呈现；
> 4. 写回 ITSM 是**人工确认后的真实出站路径**（`tests/test_itsm_client.py` 用本地 HTTP 替身断言协议），**本轮无真实 ITSM 环境**，故截图中不出现「写回成功回执」的真实画面——凭据位（`ITSM_BASE_URL`/`ITSM_TOKEN`）缺失时 `doctor` 报「缺失」而非假装可用。
>
> 一句话：目标卡给方向，实测截图给证据，差距如实写在这里，不用效果图冒充实测。

---

## 架构与数据流

```
投递目录 / 只读视图 / 正式接口          ┌──────────────────────────┐
        │                              │  取数适配层 adapters/      │
        │  CSV / xlsx                   │  统一产出 FaultEvent       │
        │  Oracle 只读视图              │  （脏行标不可解析并计数）   │
        │  HTTP 回执                    └────────────┬─────────────┘
        ▼                                           ▼
  ┌───────────┐   ┌──────────────────────────────────────────┐
  │ 原始记录   │──▶│ 内核 engine/                             │
  │（可回指行） │   │ normalize 错误码标准化 + 报文摘要        │
  └───────────┘   │ retrieve  检索（先卡阈值，再排序）         │
                  │ evidence  依据卡组装（缺出处即剔除）        │
                  └───────────────┬──────────────────────────┘
                                  ▼
                    out/fault_facts.jsonl（只增不改）
                    out/evidence_cards.json（每条带出处行号）
                                  │
                       人工逐条勾选确认（未确认零出站调用）
                                  ▼
                  ┌───────────────────────────────────────┐
                  │ 幂等写回 ITSM                         │
                  │ POST /api/v1/incidents                │
                  │ Idempotency-Key + 11 个 body 字段      │
                  └───────────────┬───────────────────────┘
                                  ▼
                    回执号落事实层 → 下次检索可命中（先例）
```

### 关键不变量

- **只增不改**：事实层只 INSERT，更正以新事实追加并指向被更正事实；原记录保留可读。
- **出处必填**：结论缺 `(source_ref, source_line)` 一律不展示，并计入「不可用结论数」，不悄悄少给一条。
- **人工闸门**：未逐条勾选前写回按钮禁用，此时出站调用计数为 0；状态绝不自动推进。
- **幂等**：同一批流水重复投递不会产生第二张单；键相同但指纹不同按 422 报人工复核，不自动重投。
- **失败不静默改数据**：取数、抽取、归并、检索、写回、模型六类失败各带稳定错误码并落操作账。

---

## 安全与合规边界

- 事实层只落接口码、标准化错误码、报文**摘要**与报文**字段名**，不落请求报文原文，不落姓名、住院号、门诊号、身份证、手机号、处方号与费用明细。
- 本产品不做诊断、不给治疗建议、不自动签名或代签；处置结论草稿一律由人工改写后提交。
- 模型输出只作候选结论与依据引用，**永不自动写回、永不自动推进状态**。

---

## 验收与自检

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 全量测试 | `python -m pytest tests/ -q` | 546 passed（含竖切自检/金标准/UI/写回/冷启动导入/审计/脱敏） |
| 金标准回归 | `python scripts/run_gold_matrix.py` | `reports/gold-matrix.json` 的 `thresholds_passed=true`（precision/recall≥门槛、负样本误附≤0.1） |
| 采集产物 | `python -m ifh.cli collect --source tests/samples/esb_error_2026-11.csv --out out/` | 采集条数 8 · 失败行 2 · 去重 1；`out/fault_facts.jsonl` 每条含 `source_ref` 与 `source_line` |
| 脏行不丢 | 同上 | `out/collect_failures.jsonl` 含 `ROW_UNDECODABLE`（第 10 行）与 `ROW_FIELD_MISSING`（第 12 行）两条 |
| 依据卡可回指 | `python -m ifh.cli search --interface HIS-ORDER-SUBMIT --top-k 5` | 命中先例 5 · 依据卡 3；每条结论带 `source_ref` + `source_line` |
| 复发识别 | 同上 | `CONN_TIMEOUT` 卡 `recurrence_count` = 3 |
| 无先例口径 | `python -m ifh.cli slice --source tests/samples/esb_error_2026-11.csv --out out/ --interface NOT-EXIST-CODE` | 摘要行带「首次出现 · 无先例」，依据卡 0 张 |
| 耗时 | 同上 | 采集 + 检索 + 落盘总耗时 < 1 秒（设计目标：出卡 20 秒内） |

---

## 项目结构

```
interface-fault-handling/
├── README.md                     # 本文件：面向信息科与访客的产品说明
├── qrcode.jpg                    # 关注公众号二维码（文末「关注我们」引用，勿删）
├── requirements.txt              # 依赖清单（竖切阶段仅标准库）
├── pyproject.toml                # 包定义与入口（src 布局，pip install -e .）
├── conftest.py                   # 让 pytest 无需安装即可导入 src/ 下的包
├── theme.qss                     # 桌面窗口样式令牌（七态/语义四色/动效时长，零裸色值）
├── design-system/                # 设计令牌与设计系统（tokens.json：配色/字号/间距/动效）
├── src/ifh/
│   ├── __init__.py               # 产品包入口
│   ├── models.py                 # FaultEvent / FaultFact / EvidenceCard 与状态枚举
│   ├── cli.py                    # 运维排障通道：collect / search / slice / doctor
│   ├── engine/
│   │   ├── normalize.py          # 错误码标准化 + 报文 sha256 摘要与形状提取
│   │   ├── retrieve.py           # 检索基线：阈值先于排序，四过滤面
│   │   ├── evidence.py           # 依据卡组装：缺出处即剔除并计数 + 台账导出
│   │   ├── cluster.py            # 归簇判定（judge_case）与候选簇排序
│   │   ├── statemachine.py       # 六态状态机：非法迁移拒绝（状态只由人工推进）
│   │   └── pipeline.py           # 采集→抽取→归并主路径
│   ├── adapters/
│   │   └── file_drop.py          # 文件投递读法：BOM / CRLF / GB18030 / 脏行 / 去重
│   ├── gateway/                  # 模型网关（OpenAI 兼容，401 即停/退避重试/降级）
│   ├── writeback/                # 幂等写回（idempotency）+ ITSM 出站（itsm_client）+ 退避重试（retry）+ 主路径（mainpath）
│   ├── storage/                  # 只增不改证据库（schema.sql + 触发器纪律）与 FTS5 索引
│   ├── audit/                    # 操作账与检索审计（ledger.py：谁在何时引用了哪条先例）
│   ├── seed/                     # 冷启动导入器（importer.py）+ 压力集生成（stress_gen.py）+ 负样本回流
│   ├── observability.py          # 结构化日志（JSON 行脱敏）+ 六类稳定错误码 + 运行摘要
│   ├── redaction.py              # 脱敏规则（八类标识符）+ 写入前统一脱敏 + 运行时校验拒写
│   └── ui/                       # 桌面常驻窗口（app.py）+ 令牌主题（theme.py）+ 控制器（controller.py）+ 托盘/worker/简报（desktop.py）+ 动效（motion.py）
├── tests/
│   ├── test_slice_vertical.py    # 竖切自检：出处行号、脏行计数、去重、无先例
│   ├── gold/                     # 金标准集（60 例手工脱敏代表性样例，判定回归用）
│   ├── stress/                   # 10^5 压力集（gen_stress_set.py 生成，不参与精度判定）
│   ├── seed_samples/             # 冷启动历史工单样例（200 条，含缺出处行）
│   └── samples/
│       └── esb_error_2026-11.csv # 真实形态样例：BOM / CRLF / GB18030 / 乱码 / 缺列 / 重复行
├── docs/
│   ├── concepts/                 # 视觉目标卡（visual-target.md：起始态/首个可用瞬间/成形态）
│   ├── screenshots/              # 真实运行截图（capture_screenshots.py 离屏真跑：主屏四态 + 终端会话 + 导出片段）
│   └── DESIGN.md                 # 令牌表与七态清单（设计系统文档）
└── out/                          # 运行产物（gitignore，不入库）
```

---

## License

MIT

---

## 关注我们

欢迎扫码关注公众号，获取项目更新与交流加群：

![关注我们](qrcode.jpg)