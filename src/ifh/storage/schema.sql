-- 接口故障处置系统 · 五表证据库 schema（任务 32）
--
-- 源产品主能力对照（spec.md §10「开源对照」）：源产品只追加事件 + 每批记录 +
-- 每次检索 + 操作记录 + 设置五类数据；本项目按院语汇改写表名与字段：
--
--   repo_id / session_id  → interface_code / batch_date
--   kind                  → fault_kind
--   memory_id             → fact_id
--
-- 表级纪律（R7 只增不改由任务 33 的触发器在数据库层强制）：
-- 本 schema 只定义结构；fault_facts / retrievals / writeback_ops / schema_migrations
-- 的 UPDATE/DELETE 拦截触发器在迁移 v2（任务 33）追加。

-- ---------------------------------------------------------------- 迁移版本表
CREATE TABLE IF NOT EXISTS schema_migrations (
    version      INTEGER PRIMARY KEY,
    applied_at   TEXT    NOT NULL,
    description  TEXT    NOT NULL
);

-- ---------------------------------------------------------------- 1. 事实表
CREATE TABLE IF NOT EXISTS fault_facts (
    fact_id                TEXT    PRIMARY KEY,          -- memory_id → fact_id
    event_time             TEXT    NOT NULL,             -- 事件发生时间（双时间之一）
    ingest_time            TEXT    NOT NULL,             -- 采集时间（双时间之一）
    interface_code         TEXT    NOT NULL,             -- repo_id → interface_code
    caller_system          TEXT    NOT NULL DEFAULT '',
    raw_error_code         TEXT    NOT NULL DEFAULT '',  -- 厂商原始码始终留原值
    normalized_error_code  TEXT    NOT NULL DEFAULT '',  -- 标准化结果单独成列
    error_text             TEXT    NOT NULL,
    payload_digest         TEXT    NOT NULL DEFAULT '',  -- 只落摘要不落报文原文
    payload_shape          TEXT    NOT NULL DEFAULT '',
    source_ref             TEXT    NOT NULL,             -- 依据卡点回原始记录的依据（R1）
    source_line            INTEGER NOT NULL DEFAULT 0,
    batch_date             TEXT    NOT NULL DEFAULT '',  -- session_id → batch_date
    source_kind            TEXT    NOT NULL DEFAULT 'file_drop',
    parse_status           TEXT    NOT NULL DEFAULT '可解析',
    normalize_status       TEXT    NOT NULL DEFAULT '精确命中',
    fault_kind             TEXT    NOT NULL DEFAULT '',  -- kind → fault_kind
    state                  TEXT    NOT NULL DEFAULT '采集',
    created_at             TEXT    NOT NULL DEFAULT '',
    summary                TEXT    NOT NULL DEFAULT '',
    handled_by             TEXT    NOT NULL DEFAULT '',  -- 工号占位，不落姓名
    receipt_id             TEXT    NOT NULL DEFAULT '',  -- ITSM 回执号（任务 46）
    card_eligible          INTEGER NOT NULL DEFAULT 1,   -- 出处缺失的补录不可出卡
    corrected_from_fact_id TEXT    NOT NULL DEFAULT '',  -- 更正以新事实追加并指向被更正事实（R7）
    is_correction          INTEGER NOT NULL DEFAULT 0
);

-- 依据卡点回原始记录要快：payload_digest 与 source_ref/source_line 索引
CREATE INDEX IF NOT EXISTS idx_facts_digest      ON fault_facts (payload_digest);
CREATE INDEX IF NOT EXISTS idx_facts_source      ON fault_facts (source_ref, source_line);
CREATE INDEX IF NOT EXISTS idx_facts_interface   ON fault_facts (interface_code);
CREATE INDEX IF NOT EXISTS idx_facts_batch       ON fault_facts (batch_date);
CREATE INDEX IF NOT EXISTS idx_facts_event_time  ON fault_facts (event_time);
-- 双时间分栏（任务 39）：采集时间也建索引——「什么时候发现的」与「什么时候
-- 发生的」分开查，倒挂事实按事件时间归类时采集时间作数据质量提示。
CREATE INDEX IF NOT EXISTS idx_facts_ingest_time ON fault_facts (ingest_time);
CREATE INDEX IF NOT EXISTS idx_facts_state       ON fault_facts (state);

-- ---------------------------------------------------------------- 2. 批次表
CREATE TABLE IF NOT EXISTS fault_batches (
    batch_id        TEXT    PRIMARY KEY,
    batch_date      TEXT    NOT NULL,
    source_kind     TEXT    NOT NULL,
    source_ref      TEXT    NOT NULL DEFAULT '',
    total_rows      INTEGER NOT NULL DEFAULT 0,
    collected       INTEGER NOT NULL DEFAULT 0,
    failures        INTEGER NOT NULL DEFAULT 0,
    duplicate_rows  INTEGER NOT NULL DEFAULT 0,
    skipped_rows    INTEGER NOT NULL DEFAULT 0,
    collect_state   TEXT    NOT NULL DEFAULT '已采到',   -- 已采到/采集中断/尚未采集（R8）
    interrupt_reason TEXT   NOT NULL DEFAULT '',
    started_at      TEXT    NOT NULL DEFAULT '',
    finished_at     TEXT    NOT NULL DEFAULT '',
    summary_json    TEXT    NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_batches_date ON fault_batches (batch_date);

-- ---------------------------------------------------------------- 3. 检索审计表
CREATE TABLE IF NOT EXISTS retrievals (
    retrieval_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    fact_id          TEXT    NOT NULL,               -- 被引用的先例
    query_interface  TEXT    NOT NULL DEFAULT '',
    query_error_code TEXT    NOT NULL DEFAULT '',
    query_keyword    TEXT    NOT NULL DEFAULT '',
    query_batch      TEXT    NOT NULL DEFAULT '',
    rank             INTEGER NOT NULL DEFAULT 0,
    score            REAL    NOT NULL DEFAULT 0.0,
    context_chars    INTEGER NOT NULL DEFAULT 0,     -- 上下文摘要长度（脱敏后）
    queried_by       TEXT    NOT NULL DEFAULT '',    -- 工号占位
    queried_at       TEXT    NOT NULL DEFAULT ''
);

-- 按先例反查「谁引用过」：fact_id 索引
CREATE INDEX IF NOT EXISTS idx_retrievals_fact ON retrievals (fact_id);
CREATE INDEX IF NOT EXISTS idx_retrievals_time ON retrievals (queried_at);

-- ---------------------------------------------------------------- 4. 写回操作账表
CREATE TABLE IF NOT EXISTS writeback_ops (
    op_id           TEXT    PRIMARY KEY,
    action          TEXT    NOT NULL,                -- writeback / collect / extract / merge / model / override
    object_type     TEXT    NOT NULL DEFAULT '',
    object_id       TEXT    NOT NULL DEFAULT '',
    result          TEXT    NOT NULL,                -- 成功 / 失败 / 在途 / 已驳回
    error_code      TEXT    NOT NULL DEFAULT '',     -- 稳定错误码（任务 53 六类口径）
    operator        TEXT    NOT NULL DEFAULT '',     -- 工号占位
    idempotency_key TEXT    NOT NULL DEFAULT '',     -- 幂等键（任务 45）
    request_id      TEXT    NOT NULL DEFAULT '',     -- 模型调用 request_id（任务 8 审计元数据落此）
    duration_ms     INTEGER NOT NULL DEFAULT 0,
    attempts        INTEGER NOT NULL DEFAULT 0,
    detail          TEXT    NOT NULL DEFAULT '',     -- 脱敏后的上下文
    created_at      TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_ops_time   ON writeback_ops (created_at);
CREATE INDEX IF NOT EXISTS idx_ops_object ON writeback_ops (object_type, object_id);
CREATE INDEX IF NOT EXISTS idx_ops_idem   ON writeback_ops (idempotency_key);

-- ---------------------------------------------------------------- 5. 设置表
CREATE TABLE IF NOT EXISTS settings (
    key        TEXT    PRIMARY KEY,
    value      TEXT    NOT NULL DEFAULT '',
    note       TEXT    NOT NULL DEFAULT '',
    updated_at TEXT    NOT NULL DEFAULT ''
);

-- ---------------------------------------------------------------- 6. 幂等去重表（任务 45）
-- 本地唯一约束先于出站调用：同键在途→拒（409 语义）、键存在指纹不同→422、
-- 见键已完成→重放回执号。键 = sha256(interface_code|error_code|payload_digest|batch_date)。
CREATE TABLE IF NOT EXISTS idempotency_keys (
    idempotency_key TEXT    PRIMARY KEY,           -- 唯一约束（并发同键只落一条）
    fingerprint     TEXT    NOT NULL,              -- 请求体指纹（sha256，422 判定用）
    state           TEXT    NOT NULL DEFAULT '在途', -- 在途 / 已完成 / 失败
    receipt_id      TEXT    NOT NULL DEFAULT '',   -- 已完成时的 ITSM 回执号
    error_code      TEXT    NOT NULL DEFAULT '',   -- 失败时的稳定错误码
    operator        TEXT    NOT NULL DEFAULT '',   -- 工号占位
    attempts        INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT    NOT NULL DEFAULT '',
    updated_at      TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_idempotency_state ON idempotency_keys (state);