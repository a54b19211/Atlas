-- V070 - 提交表的两条检查约束一次放宽到位（M69 第二段和审核页改版共用；只改约束，不动数据、不加表、不加列）。
-- 约束名和原值已在正式库只读核实（12-02）：
--   judgment_submissions_kind_check   原为 kind   IN ('country','same_drug','same_company','drug_link')
--   judgment_submissions_choice_check 原为 choice IN ('unsure','not_drug','none_of_these')
-- kind 加 not_drug_name（M69 第二段：是不是药名）；choice 加 is_drug（是药名）、insufficient（审核页改版：依据不够）。
-- 列由 V071 加；V071 要排在本迁移之后。
ALTER TABLE judgment_submissions DROP CONSTRAINT IF EXISTS judgment_submissions_kind_check;
ALTER TABLE judgment_submissions ADD CONSTRAINT judgment_submissions_kind_check CHECK (kind IN ('country', 'same_drug', 'same_company', 'drug_link', 'not_drug_name'));
ALTER TABLE judgment_submissions DROP CONSTRAINT IF EXISTS judgment_submissions_choice_check;
ALTER TABLE judgment_submissions ADD CONSTRAINT judgment_submissions_choice_check CHECK (choice IN ('unsure', 'not_drug', 'none_of_these', 'is_drug', 'insufficient'));
