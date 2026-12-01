-- V024 — M20：对象表的 kind 加 regulatory（药审中心四张名单里的一条记录，id_scheme 为 cde_list）。
-- 只追加一个类别、不写死整张列表：读出现有约束里的类别，加上 regulatory 再重建（别的卡也会加类别，如 application、region）。
-- 写入见 core_engine/regulatory.py。迁移不要求编号连着（本号排在已执行的 V027 之前，migrate.py 按文件名记哪些跑过）。
DO $$
DECLARE
    def   TEXT;
    kinds TEXT[];
BEGIN
    SELECT pg_get_constraintdef(oid) INTO def
      FROM pg_constraint
     WHERE conname = 'atlas_objects_kind_check' AND conrelid = 'atlas_objects'::regclass;
    SELECT COALESCE(array_agg(t.x[1]), ARRAY[]::TEXT[]) INTO kinds
      FROM regexp_matches(COALESCE(def, ''), '''([a-z_]+)''', 'g') AS t(x);
    IF NOT ('regulatory' = ANY (kinds)) THEN
        kinds := array_append(kinds, 'regulatory'::TEXT);
    END IF;
    ALTER TABLE atlas_objects DROP CONSTRAINT IF EXISTS atlas_objects_kind_check;
    EXECUTE 'ALTER TABLE atlas_objects ADD CONSTRAINT atlas_objects_kind_check CHECK (kind IN ('
            || (SELECT string_agg(quote_literal(k), ', ') FROM unnest(kinds) AS k) || '))';
END
$$;
