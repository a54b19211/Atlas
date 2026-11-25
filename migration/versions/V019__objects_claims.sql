-- V019 — 对象表 + 说法表（S1 初步观点）。对象只按强编号认；说法只追加，不改不删。
-- 写入见 core_engine/objects.py，接口见 api/routers/objects.py。

CREATE TABLE IF NOT EXISTS atlas_objects (
    object_id  TEXT        PRIMARY KEY,
    kind       TEXT        NOT NULL CHECK (kind IN ('trial', 'org', 'drug')),
    id_scheme  TEXT        NOT NULL,          -- trial: nct；org: uscc / registry_name；drug: dev_code / name
    id_value   TEXT        NOT NULL,
    name       TEXT        NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (kind, id_scheme, id_value)
);

CREATE TABLE IF NOT EXISTS atlas_claims (
    claim_id   BIGSERIAL   PRIMARY KEY,
    subject_id TEXT        NOT NULL REFERENCES atlas_objects(object_id),
    predicate  TEXT        NOT NULL,          -- trial.phase / trial.status / trial.sponsor / trial.studies / org.country
    value      JSONB       NOT NULL,
    method     TEXT        NOT NULL CHECK (method IN ('registry', 'model', 'reviewed')),
    version_id TEXT,                          -- fabric 版本号；模型判定的可为空
    quote      TEXT        NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_atlas_claims_subject ON atlas_claims (subject_id, predicate, claim_id);

-- 只追加：改和删一律报错
CREATE OR REPLACE FUNCTION atlas_claims_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION USING MESSAGE = 'atlas_claims 只追加，不能 ' || TG_OP;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_atlas_claims_append_only ON atlas_claims;
CREATE TRIGGER trg_atlas_claims_append_only BEFORE UPDATE OR DELETE ON atlas_claims
    FOR EACH ROW EXECUTE FUNCTION atlas_claims_append_only();

-- 申办方国家：按规范化名缓存模型判定，一个名只问一次
CREATE TABLE IF NOT EXISTS atlas_org_country_cache (
    name_norm  TEXT        PRIMARY KEY,
    country    TEXT        NOT NULL,          -- ISO 3166-1 alpha-2 或 unknown
    reason     TEXT        NOT NULL DEFAULT '',
    model      TEXT        NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
