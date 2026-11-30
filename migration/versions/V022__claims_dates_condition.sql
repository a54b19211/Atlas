-- V022 — M10：说法表加两栏（事情发生日、来源公布日），对象表的 kind 加 condition（适应症，MeSH 号）。
-- 说法表仍然只追加：加列不动旧行。写入见 core_engine/objects.py。
ALTER TABLE atlas_claims ADD COLUMN IF NOT EXISTS event_date  DATE;   -- 事情发生日：只在来源明写了才填
ALTER TABLE atlas_claims ADD COLUMN IF NOT EXISTS source_date DATE;   -- 来源公布日：试验类说法填登记更新公布日

ALTER TABLE atlas_objects DROP CONSTRAINT IF EXISTS atlas_objects_kind_check;
ALTER TABLE atlas_objects ADD CONSTRAINT atlas_objects_kind_check CHECK (kind IN ('trial', 'org', 'drug', 'condition'));
