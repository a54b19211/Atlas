-- V030 — M53：全球药物试验进对象册。两张新表：读底账的运行记录、范围内试验的暂存和记账。
-- 不改任何已有的表（atlas_objects 的 kind 限制也不动）。写入见 core_engine/global_trials.py。

CREATE TABLE IF NOT EXISTS atlas_global_runs (
    run_id      BIGSERIAL   PRIMARY KEY,
    mode        TEXT        NOT NULL CHECK (mode IN ('full', 'incr')),
    started_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    cutoff      TIMESTAMPTZ,                       -- 全量读用的截止时刻
    seq_from    BIGINT      NOT NULL DEFAULT 0,    -- 增量：从哪个发布序号之后读；全量为 0
    seq_to      BIGINT,                            -- 读到的水位（全量＝第一页的 coverage.max_seq）
    cursor      TEXT,                              -- 全量翻页游标，停了可接着读
    pages       INTEGER     NOT NULL DEFAULT 0,
    scanned     INTEGER     NOT NULL DEFAULT 0,
    in_scope    INTEGER     NOT NULL DEFAULT 0,
    state       TEXT        NOT NULL CHECK (state IN ('running', 'stopped', 'staged', 'failed')),
    stop_reason TEXT,
    counters    JSONB       NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS atlas_global_trials (
    nct             TEXT        PRIMARY KEY,
    version_id      TEXT        NOT NULL,          -- 暂存的 fabric 版本号
    published_seq   BIGINT,
    extract         JSONB       NOT NULL,          -- 从版本里摘出的几项，形状同 fabric 版本条目
    applied_version TEXT,                          -- 已写进对象册的版本号；和 version_id 不同就还要处理
    in_census       BOOLEAN     NOT NULL DEFAULT FALSE,
    census_pull_id  INTEGER,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_atlas_global_pending ON atlas_global_trials (nct)
    WHERE applied_version IS DISTINCT FROM version_id;
