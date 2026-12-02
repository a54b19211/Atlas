-- V068 - 公网审核补八：同一条最多分给两个人（判断提交和标注都按这个分）。
-- 新表 review_assignments：谁被分到哪一条。同一条最多两个人由写入时的检查保证。只加表。
CREATE TABLE IF NOT EXISTS review_assignments (
    id           BIGSERIAL PRIMARY KEY,
    task         TEXT NOT NULL CHECK (task IN ('judgment', 'label')),
    item_key     TEXT NOT NULL,
    assignee     TEXT NOT NULL,
    group_id     TEXT NOT NULL,
    assigned_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (task, item_key, assignee)
);
CREATE INDEX IF NOT EXISTS idx_review_assignments_assignee ON review_assignments (task, assignee);
-- 同一条分给两个人，两人各自提交：待过的唯一限制从“同一对象同类只许一条”改成“同一人同一对象同类只许一条”（先删后建，不动数据）。
DROP INDEX IF EXISTS uq_judgment_submissions_pending;
CREATE UNIQUE INDEX IF NOT EXISTS uq_judgment_submissions_pending ON judgment_submissions
    (kind, LEAST(object_id, COALESCE(other_id, '')), GREATEST(object_id, COALESCE(other_id, '')), submitter) WHERE status = 'pending_teacher';
