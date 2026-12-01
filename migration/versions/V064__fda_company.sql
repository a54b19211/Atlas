-- V064 — 美国药监局信函和召回里的公司（core_engine/fda_company.py）：只加索引，不动数据、不改表结构。
-- 公司对象上的标记说法 org.fda_company 用来在 M60 等人核清单里找出这批公司，只含这一种说法的部分索引（同 V041 的写法）。
CREATE INDEX IF NOT EXISTS idx_atlas_claims_fda_company ON atlas_claims (subject_id) WHERE predicate = 'org.fda_company';
