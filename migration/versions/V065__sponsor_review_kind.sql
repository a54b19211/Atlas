-- V065 — 申办方表加"复核来源"（M68）。review_kind：human＝人在 M60 或 census review 点过的；
-- web_search＝AI 会话上网查的、复核出处里带网址；model＝没有网址出处（凭已知），按模型判定；空＝没复核过。
-- 国别口径不变：有 reviewed_country 的行，生效国别和算不算中国都照旧取它；review_kind 只改标签，决定"算不算人复核"和进不进 M60 等人核清单。
-- 现有 reviewed_at 非空的行（11-30 按清单批量灌的）：出处里有 http(s) 网址的标 web_search，其余标 model。只标记不删，出处原样保留。
ALTER TABLE atlas_sponsors ADD COLUMN IF NOT EXISTS review_kind TEXT;
ALTER TABLE atlas_sponsors DROP CONSTRAINT IF EXISTS atlas_sponsors_review_kind_chk;
ALTER TABLE atlas_sponsors ADD CONSTRAINT atlas_sponsors_review_kind_chk CHECK (review_kind IN ('web_search', 'model', 'human'));
UPDATE atlas_sponsors SET review_kind = CASE WHEN reviewed_evidence ~* 'https?://' THEN 'web_search' ELSE 'model' END
 WHERE reviewed_at IS NOT NULL AND review_kind IS NULL;
