-- V031 — M52：药名消歧接到骨架。公开库（NCI 术语库、ChEMBL）的本地表、药别名查找表；说法表的来路取值加 public_db、licensed。
-- 写入见 core_engine/public_db.py、core_engine/drug_identity.py。不改已有表的数据；说法表仍只追加。

ALTER TABLE atlas_claims DROP CONSTRAINT IF EXISTS atlas_claims_method_check;
ALTER TABLE atlas_claims ADD CONSTRAINT atlas_claims_method_check
    CHECK (method IN ('registry', 'model', 'reviewed', 'public_db', 'licensed'));

CREATE TABLE IF NOT EXISTS atlas_pubdb_versions (
    version_id    BIGSERIAL   PRIMARY KEY,
    source        TEXT        NOT NULL CHECK (source IN ('ncit', 'chembl')),
    version       TEXT        NOT NULL,
    downloaded_at TIMESTAMPTZ,
    manifest      JSONB       NOT NULL DEFAULT '{}'::jsonb,
    status        TEXT        NOT NULL CHECK (status IN ('ready', 'active', 'previous', 'retired')),
    counts        JSONB       NOT NULL DEFAULT '{}'::jsonb,
    loaded_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    activated_at  TIMESTAMPTZ,
    UNIQUE (source, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_atlas_pubdb_active   ON atlas_pubdb_versions (source) WHERE status = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS uq_atlas_pubdb_previous ON atlas_pubdb_versions (source) WHERE status = 'previous';

CREATE TABLE IF NOT EXISTS atlas_ncit_concepts (
    version_id     BIGINT NOT NULL REFERENCES atlas_pubdb_versions(version_id),
    code           TEXT   NOT NULL,
    name           TEXT   NOT NULL DEFAULT '',
    definition     TEXT   NOT NULL DEFAULT '',
    semantic_types JSONB  NOT NULL DEFAULT '[]'::jsonb,
    parent_codes   JSONB  NOT NULL DEFAULT '[]'::jsonb,
    parent_names   JSONB  NOT NULL DEFAULT '[]'::jsonb,
    synonyms       JSONB  NOT NULL DEFAULT '[]'::jsonb,
    PRIMARY KEY (version_id, code)
);
CREATE TABLE IF NOT EXISTS atlas_ncit_names (
    version_id   BIGINT NOT NULL REFERENCES atlas_pubdb_versions(version_id),
    name_norm    TEXT   NOT NULL,
    name_compact TEXT,                              -- 只有长得像研发代号的写法才填
    code         TEXT   NOT NULL,
    PRIMARY KEY (version_id, name_norm, code)
);
CREATE INDEX IF NOT EXISTS idx_ncit_names_compact ON atlas_ncit_names (version_id, name_compact) WHERE name_compact IS NOT NULL;

CREATE TABLE IF NOT EXISTS atlas_chembl_molecules (
    version_id        BIGINT NOT NULL REFERENCES atlas_pubdb_versions(version_id),
    chembl_id         TEXT   NOT NULL,
    parent_chembl_id  TEXT,
    pref_name         TEXT,
    molecule_type     TEXT,
    max_phase         NUMERIC,
    PRIMARY KEY (version_id, chembl_id)
);
CREATE TABLE IF NOT EXISTS atlas_chembl_names (
    version_id   BIGINT NOT NULL REFERENCES atlas_pubdb_versions(version_id),
    name_norm    TEXT   NOT NULL,
    name_compact TEXT,
    chembl_id    TEXT   NOT NULL,
    PRIMARY KEY (version_id, name_norm, chembl_id)
);
CREATE INDEX IF NOT EXISTS idx_chembl_names_compact ON atlas_chembl_names (version_id, name_compact) WHERE name_compact IS NOT NULL;
CREATE TABLE IF NOT EXISTS atlas_chembl_mechanisms (       -- M24 读；M52 只导进来
    version_id        BIGINT NOT NULL REFERENCES atlas_pubdb_versions(version_id),
    mec_id            BIGINT NOT NULL,
    chembl_id         TEXT   NOT NULL,
    parent_chembl_id  TEXT,
    mechanism         TEXT,
    action_type       TEXT,
    target_chembl_id  TEXT,
    target_name       TEXT,
    target_type       TEXT,
    gene_symbols      JSONB  NOT NULL DEFAULT '[]'::jsonb,
    PRIMARY KEY (version_id, mec_id)
);
CREATE INDEX IF NOT EXISTS idx_chembl_mech_mol ON atlas_chembl_mechanisms (version_id, chembl_id);

-- 登记库干预栏里并排写的名字（trial.drug_aliases 说法派生，可整张重建）
CREATE TABLE IF NOT EXISTS atlas_drug_alias_index (
    object_id     TEXT   NOT NULL,
    alias_norm    TEXT   NOT NULL,
    alias_compact TEXT,
    kind          TEXT   NOT NULL CHECK (kind IN ('name', 'alias')),   -- name：对象自己的名字；alias：别名栏里的
    claim_id      BIGINT,
    PRIMARY KEY (object_id, alias_norm, kind)
);
CREATE INDEX IF NOT EXISTS idx_drug_alias_norm ON atlas_drug_alias_index (alias_norm);
CREATE INDEX IF NOT EXISTS idx_drug_alias_compact ON atlas_drug_alias_index (alias_compact) WHERE alias_compact IS NOT NULL;
