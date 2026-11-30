-- V028 — M7 补丁（R10、R11）。
-- first_pull_id：一个申办方名第一次出现在哪一盘快照，写入后不再改；补丁上线时已有的行留空。
-- atlas_org_country_sites_cache：带着试验点国家再问模型的结果，和只看名字的缓存（atlas_org_country_cache）分开存，不覆盖它。
ALTER TABLE atlas_sponsors ADD COLUMN IF NOT EXISTS first_pull_id BIGINT;

CREATE TABLE IF NOT EXISTS atlas_org_country_sites_cache (
    name_norm  TEXT        PRIMARY KEY,
    country    TEXT        NOT NULL,          -- ISO 3166-1 alpha-2 或 unknown
    reason     TEXT        NOT NULL DEFAULT '',
    model      TEXT        NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
