-- V021 — 申办方表（M7）。每个主申办方一行：国家、复核标记、已知试验数。可重算（python -m core_engine.census sponsors），
-- 人工复核的三栏（reviewed_*）重算时保留。写入见 core_engine/census.py，接口见 api/routers/census.py。

CREATE TABLE IF NOT EXISTS atlas_sponsors (
    name_norm         TEXT        PRIMARY KEY,
    name              TEXT        NOT NULL,
    lead_class        TEXT,                              -- 快照里出现最多的类别；只在 Atlas 里的机构为空
    country           TEXT        NOT NULL,              -- ISO 3166-1 alpha-2 或 unknown
    country_method    TEXT        NOT NULL,              -- model
    needs_review      BOOLEAN     NOT NULL DEFAULT FALSE,
    exempt_place      TEXT,                              -- 名称里命中的中国地名（按名称里的写法）
    known_trials      INTEGER     NOT NULL DEFAULT 0,
    site_trials       INTEGER     NOT NULL DEFAULT 0,    -- 登记了试验点的已知试验数
    cn_site_trials    INTEGER     NOT NULL DEFAULT 0,    -- 试验点含中国内地、香港或澳门的已知试验数
    reviewed_country  TEXT,
    reviewed_evidence TEXT,
    reviewed_at       TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_atlas_sponsors_country ON atlas_sponsors (country);
