-- 迁移 v2（任务 33）：只增不改触发器 + FTS5 虚表与索引同步触发器。
--
-- 纪律：
-- - fault_facts 表级 UPDATE/DELETE 一律拒绝（RAISE(ABORT)），更正以新事实追加
--   （R7）；被拒绝的越权操作由存储层捕获后写 append_violations 审计表
--   （触发器内 RAISE 会回滚本语句的全部改动，审计只能落在语句之外）；
-- - FTS5 虚表 fault_facts_fts 存应用层分词后的检索文本；表只增不改，
--   故只需 AFTER INSERT 同步触发器（分词函数 ifh_fts_tokens 由存储层以
--   deterministic 方式注册进连接）；
-- - 索引重建命令（store.rebuild_fts）从事实表全量重建 FTS，重建前后
--   检索结果集必须逐条一致（任务 33/43 验收）。

CREATE TABLE IF NOT EXISTS append_violations (
    violation_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    object_table  TEXT    NOT NULL,
    object_id     TEXT    NOT NULL DEFAULT '',
    action        TEXT    NOT NULL,
    operator      TEXT    NOT NULL DEFAULT '',
    reason        TEXT    NOT NULL DEFAULT '',
    created_at    TEXT    NOT NULL DEFAULT ''
);

CREATE TRIGGER IF NOT EXISTS trg_facts_no_update
BEFORE UPDATE ON fault_facts
BEGIN
    SELECT RAISE(ABORT, 'APPEND_ONLY_VIOLATION: fault_facts 只增不改，更正须以新事实追加（R7）');
END;

CREATE TRIGGER IF NOT EXISTS trg_facts_no_delete
BEFORE DELETE ON fault_facts
BEGIN
    SELECT RAISE(ABORT, 'APPEND_ONLY_VIOLATION: fault_facts 只增不改，原记录不可删除（R7）');
END;

CREATE VIRTUAL TABLE IF NOT EXISTS fault_facts_fts USING fts5(
    fact_id UNINDEXED,
    tokens
);

CREATE TRIGGER IF NOT EXISTS trg_facts_fts_sync
AFTER INSERT ON fault_facts
BEGIN
    INSERT INTO fault_facts_fts (fact_id, tokens)
    VALUES (
        new.fact_id,
        ifh_fts_tokens(new.error_text, new.summary, new.interface_code,
                       new.raw_error_code, new.normalized_error_code, new.payload_shape)
    );
END;

-- 审计表只增不改（任务 13）：与事实层同一套触发器纪律。
-- retrievals / writeback_ops 是「谁在何时引用了哪条先例 / 做了什么动作」的
-- 唯一证据，UPDATE/DELETE 一律拒绝（RAISE(ABORT)），更正只能追加新行。
CREATE TRIGGER IF NOT EXISTS trg_retrievals_no_update
BEFORE UPDATE ON retrievals
BEGIN
    SELECT RAISE(ABORT, 'APPEND_ONLY_VIOLATION: retrievals 审计只增不改（任务 13）');
END;

CREATE TRIGGER IF NOT EXISTS trg_retrievals_no_delete
BEFORE DELETE ON retrievals
BEGIN
    SELECT RAISE(ABORT, 'APPEND_ONLY_VIOLATION: retrievals 审计只增不改（任务 13）');
END;

CREATE TRIGGER IF NOT EXISTS trg_writeback_ops_no_update
BEFORE UPDATE ON writeback_ops
BEGIN
    SELECT RAISE(ABORT, 'APPEND_ONLY_VIOLATION: writeback_ops 操作账只增不改（任务 13）');
END;

CREATE TRIGGER IF NOT EXISTS trg_writeback_ops_no_delete
BEFORE DELETE ON writeback_ops
BEGIN
    SELECT RAISE(ABORT, 'APPEND_ONLY_VIOLATION: writeback_ops 操作账只增不改（任务 13）');
END;