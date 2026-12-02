-- V071 - 审核页改版（第一步）：提交表只加列，不动约束。
-- 约束（kind 加 not_drug_name、choice 加 insufficient 等）归 V070（M69 组长）一次改完；本迁移要等 V070 合了才能存 choice='insufficient'。
-- source_opened：这次提交前点开过的出处网址；program_pick：程序初判（后端算，国家代码）；program_pick_shown：人选完后是否看到了初判；
-- disagree_note：和初判不一致时写的说明（老师屏标出）。
ALTER TABLE judgment_submissions ADD COLUMN IF NOT EXISTS source_opened JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE judgment_submissions ADD COLUMN IF NOT EXISTS program_pick TEXT;
ALTER TABLE judgment_submissions ADD COLUMN IF NOT EXISTS program_pick_shown BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE judgment_submissions ADD COLUMN IF NOT EXISTS disagree_note TEXT;
