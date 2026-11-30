-- V033 — M54：建图记录和临场查询存档。图本身在图数据库里（只由 core_engine/graph_build.py 生成），这里只记"建了哪几份、读到哪"。
-- 不改任何已有的表。

CREATE TABLE IF NOT EXISTS atlas_graph_builds (
    build_id            BIGSERIAL   PRIMARY KEY,
    status              TEXT        NOT NULL CHECK (status IN ('building', 'built', 'active', 'previous', 'retired', 'failed')),
    built_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    skeleton_version_id BIGINT      REFERENCES atlas_skeleton_versions(version_id),
    skeleton_label      TEXT,                                   -- 如 "OptimusKG 3.2"，接口原样带出
    skeleton_license    TEXT,
    rules_version       TEXT,
    data_dir            TEXT,
    source_mark         JSONB       NOT NULL DEFAULT '{}'::jsonb,  -- 建图时读到的说法表最大 claim_id、各类对象数、普查盘编号
    counts              JSONB       NOT NULL DEFAULT '{}'::jsonb,  -- {"nodes": {标签: 数}, "rels": {线类型: 数}}
    skipped             JSONB       NOT NULL DEFAULT '{}'::jsonb,  -- 没建的线：线类型 → 原因 → 条数
    by_rule             JSONB       NOT NULL DEFAULT '{}'::jsonb,  -- 按规则不画的线：禁忌、超说明书、非靶点关系、未配对的同名对
    not_connected       JSONB       NOT NULL DEFAULT '[]'::jsonb,  -- 还没接入的类别和缺什么
    checks              JSONB       NOT NULL DEFAULT '{}'::jsonb,  -- 验收 A1 的三行差值、导入自检
    import_log          TEXT,
    confirm_note        TEXT,
    activated_at        TIMESTAMPTZ
);
-- 同一时刻最多一份在用、一份上一版
CREATE UNIQUE INDEX IF NOT EXISTS uq_atlas_graph_active   ON atlas_graph_builds ((TRUE)) WHERE status = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS uq_atlas_graph_previous ON atlas_graph_builds ((TRUE)) WHERE status = 'previous';

CREATE TABLE IF NOT EXISTS atlas_graph_adhoc (
    id         BIGSERIAL   PRIMARY KEY,
    ran_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    build_id   BIGINT,
    statement  TEXT        NOT NULL,
    params     JSONB       NOT NULL DEFAULT '{}'::jsonb,
    row_count  INTEGER,
    rows_head  JSONB,                                          -- 前 200 行
    elapsed_ms INTEGER,
    error      TEXT
);
