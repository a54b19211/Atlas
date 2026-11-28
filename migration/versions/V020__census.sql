-- V020 — 普查盘快照（M6）。每次取数一份完整快照，旧快照保留。
-- 写入见 core_engine/census.py，接口见 api/routers/census.py。盘定义见 ontology/census.json。

CREATE TABLE IF NOT EXISTS atlas_census_pulls (
    pull_id        BIGSERIAL   PRIMARY KEY,
    census_id      TEXT        NOT NULL,
    census_version TEXT        NOT NULL,
    query          TEXT        NOT NULL,     -- 盘定义里的官方查询式（只在对账时用）
    started_at     TIMESTAMPTZ NOT NULL,
    finished_at    TIMESTAMPTZ,
    total_reported INTEGER,                  -- 同一时刻官方接口按查询式报的总数；没取到为空
    rows           INTEGER     NOT NULL DEFAULT 0,   -- 从 fabric 底账筛出来的条数
    ok             BOOLEAN     NOT NULL DEFAULT FALSE
);
CREATE INDEX IF NOT EXISTS idx_atlas_census_pulls_census ON atlas_census_pulls (census_id, finished_at DESC);

CREATE TABLE IF NOT EXISTS atlas_census_members (
    pull_id                 BIGINT  NOT NULL REFERENCES atlas_census_pulls(pull_id),
    nct                     TEXT    NOT NULL,
    title                   TEXT,
    status                  TEXT,
    phases                  JSONB   NOT NULL DEFAULT '[]'::jsonb,
    first_posted            DATE,
    last_update_posted      DATE,
    primary_completion      TEXT,            -- 按接口原样，可能只有年月
    primary_completion_type TEXT,
    enrollment              INTEGER,
    enrollment_type         TEXT,
    lead_sponsor            TEXT,
    lead_sponsor_norm       TEXT,
    lead_class              TEXT,
    collaborators           JSONB   NOT NULL DEFAULT '[]'::jsonb,   -- [{name, class}]
    conditions              JSONB   NOT NULL DEFAULT '[]'::jsonb,
    mesh_ids                JSONB   NOT NULL DEFAULT '[]'::jsonb,
    mesh_ancestors          JSONB   NOT NULL DEFAULT '[]'::jsonb,
    intervention_types      JSONB   NOT NULL DEFAULT '[]'::jsonb,
    interventions           JSONB   NOT NULL DEFAULT '[]'::jsonb,
    arm_drugs               JSONB   NOT NULL DEFAULT '[]'::jsonb,   -- 试验组（EXPERIMENTAL）臂的干预名，去掉冒号前的类型
    countries               JSONB   NOT NULL DEFAULT '[]'::jsonb,
    cn_states               JSONB   NOT NULL DEFAULT '[]'::jsonb,
    allocation              TEXT,
    PRIMARY KEY (pull_id, nct)
);
CREATE INDEX IF NOT EXISTS idx_atlas_census_members_nct ON atlas_census_members (nct);
