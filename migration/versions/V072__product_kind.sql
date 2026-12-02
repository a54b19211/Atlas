-- V072 — T1-06（链一）：药的第三层“上市产品”进对象册。只放宽 atlas_objects.kind 的约束，加上 'product'；
-- 不加表、不加列、不动已有行。产品的属性和关系都写在现有的说法表 atlas_claims 里（core_engine/products.py）。
-- 撤回：产品写入只追加说法、按批次撤回（products.py retract）；这条约束本身若要收回，得先确认对象表里没有 kind='product' 的行。
ALTER TABLE atlas_objects DROP CONSTRAINT IF EXISTS atlas_objects_kind_check;
ALTER TABLE atlas_objects ADD CONSTRAINT atlas_objects_kind_check
    CHECK (kind IN ('trial', 'org', 'drug', 'condition', 'application', 'regulatory', 'product'));
