-- V041 — M60：人的判断。只加索引，不动数据、不改表结构。
-- 判断存成说法表里的 human.judgment（来路 reviewed，说法表本来就只追加），留痕页按它查；写入见 core_engine/judgments.py，接口见 api/routers/judgments.py。
CREATE INDEX IF NOT EXISTS idx_atlas_claims_human ON atlas_claims (claim_id DESC) WHERE predicate = 'human.judgment';
