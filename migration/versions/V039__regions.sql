-- V039 — M32 属地第一批（R1、R2、R2a、R3、R5、R7）。写入见 core_engine/regions.py，查询口见 api/routers/regions.py。
-- 属地栏放单独的表，不改 atlas_sponsors；不建对象册里的地区对象，不写属地说法；没有集团的栏（第二批）；没有模型候选的缓存表。

-- 一名一行，只收"中国企业申办方"范围内的名（census.is_china_sponsor 且 INDUSTRY）。可重算：python -m core_engine.regions recompute
CREATE TABLE IF NOT EXISTS atlas_sponsor_regions (
    name_norm         TEXT        PRIMARY KEY REFERENCES atlas_sponsors(name_norm) ON DELETE CASCADE ON UPDATE CASCADE,
    province_code     TEXT,                          -- 六位行政区划代码；香港 810000、澳门 820000
    city_code         TEXT,
    region_basis      TEXT        CHECK (region_basis IN ('reviewed', 'filing', 'name')),   -- 第一批只出现 reviewed、name
    region_evidence   TEXT,                          -- 名称原文和命中的地名，或复核出处
    region_ambiguous  BOOLEAN     NOT NULL DEFAULT FALSE,
    region_candidates JSONB       NOT NULL DEFAULT '[]'::jsonb,   -- 只是候选，不进任何计数
    dict_id           BIGINT,                        -- 登记名对上的字典机构编号（entity_dict.id），只记录，不传属地
    dual_hq           BOOLEAN     NOT NULL DEFAULT FALSE,         -- M7 复核依据以"中美双总部"开头
    computed_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_atlas_sponsor_regions_province ON atlas_sponsor_regions (province_code);

-- 字典一侧：中文企业全称判出的省市（以后 CDE 申请人的属地从这里取）
CREATE TABLE IF NOT EXISTS atlas_org_regions (
    dict_id           BIGINT      PRIMARY KEY,
    province_code     TEXT,
    city_code         TEXT,
    region_basis      TEXT        CHECK (region_basis IN ('reviewed', 'filing', 'name')),
    region_evidence   TEXT,
    region_ambiguous  BOOLEAN     NOT NULL DEFAULT FALSE,
    region_candidates JSONB       NOT NULL DEFAULT '[]'::jsonb,
    computed_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 人工复核结论，重算不丢。kind：sponsor（subject 是登记规范名）或 dict（subject 是字典编号）。没有出处的不收。
CREATE TABLE IF NOT EXISTS atlas_region_reviews (
    kind          TEXT        NOT NULL CHECK (kind IN ('sponsor', 'dict')),
    subject       TEXT        NOT NULL,
    province_code TEXT        NOT NULL,
    city_code     TEXT,
    evidence      TEXT        NOT NULL CHECK (btrim(evidence) <> ''),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (kind, subject)
);

-- 普查盘成员：中国试验点城市（M6 取数加的一栏；下一份周快照起才有，旧快照不补）
ALTER TABLE atlas_census_members ADD COLUMN IF NOT EXISTS cn_cities JSONB NOT NULL DEFAULT '[]'::jsonb;
