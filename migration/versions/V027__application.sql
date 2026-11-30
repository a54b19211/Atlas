-- V027 — M45：对象表的 kind 加 application（CDE 受理号，id_scheme 为 cde_accept）。
-- 写入见 core_engine/applications.py，接口见 api/routers/objects.py。迁移不要求编号连着（V023 到 V026 分给了别的卡）。
ALTER TABLE atlas_objects DROP CONSTRAINT IF EXISTS atlas_objects_kind_check;
ALTER TABLE atlas_objects ADD CONSTRAINT atlas_objects_kind_check
    CHECK (kind IN ('trial', 'org', 'drug', 'condition', 'application'));

-- 按谓词取"每个受理号最新一条"（清单、按季度数）要扫整个谓词，给它一个索引
CREATE INDEX IF NOT EXISTS idx_atlas_claims_predicate ON atlas_claims (predicate, subject_id, claim_id DESC);
