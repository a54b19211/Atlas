-- V069 - M69 认药人核：学生提交表多收一类（drug_link，认药）。只放宽两条已有的检查约束，不动数据、不加表、不加列。
-- 为什么必须改：CHECK 约束不能就地加值，只能删了重建（V067 同做法）。约束名已在库里只读核实：
--   judgment_submissions_kind_check   原为 kind   IN ('country','same_drug','same_company')
--   judgment_submissions_choice_check 原为 choice IN ('unsure','not_drug')
-- 认药的答案：认到某个候选（choice 空，payload 里带 anchor）、都不是（none_of_these）、这不是药名（not_drug）、拿不准（unsure）。
-- 后三种只记意见，老师看过即可，不写说法（同 V067 的做法）。第二段的 not_drug_name（是不是药名）到时再放宽 kind，这一版不放。
ALTER TABLE judgment_submissions DROP CONSTRAINT IF EXISTS judgment_submissions_kind_check;
ALTER TABLE judgment_submissions ADD CONSTRAINT judgment_submissions_kind_check CHECK (kind IN ('country', 'same_drug', 'same_company', 'drug_link'));
ALTER TABLE judgment_submissions DROP CONSTRAINT IF EXISTS judgment_submissions_choice_check;
ALTER TABLE judgment_submissions ADD CONSTRAINT judgment_submissions_choice_check CHECK (choice IN ('unsure', 'not_drug', 'none_of_these'));
