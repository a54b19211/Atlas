-- V067 - 公网审核补四：用时、理由、两个新选项。只加列；两处检查约束放宽（多允许 not_drug），不动已有数据。
-- 提交表：choice 空＝是/不是（照旧写说法）；unsure / not_drug 只记下意见，老师看过即可，不写说法。
ALTER TABLE judgment_submissions ADD COLUMN IF NOT EXISTS choice TEXT CHECK (choice IN ('unsure', 'not_drug'));
ALTER TABLE judgment_submissions ADD COLUMN IF NOT EXISTS reason_code TEXT;
ALTER TABLE judgment_submissions ADD COLUMN IF NOT EXISTS seconds INTEGER CHECK (seconds IS NULL OR seconds >= 0);
-- 标注：每条的用时；答案多一个 not_drug（这不是药名）。老师定的结果同样。
ALTER TABLE label_answers ADD COLUMN IF NOT EXISTS seconds INTEGER CHECK (seconds IS NULL OR seconds >= 0);
ALTER TABLE label_answers DROP CONSTRAINT IF EXISTS label_answers_answer_check;
ALTER TABLE label_answers ADD CONSTRAINT label_answers_answer_check CHECK (answer IN ('same', 'different', 'unsure', 'not_drug'));
ALTER TABLE label_decisions DROP CONSTRAINT IF EXISTS label_decisions_answer_check;
ALTER TABLE label_decisions ADD CONSTRAINT label_decisions_answer_check CHECK (answer IN ('same', 'different', 'unsure', 'not_drug'));
