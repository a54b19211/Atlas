-- V066 — 公网审核最小一版：学生提交的判断（待老师过）、标注题、答案、老师定的结果。只加表，不动已有数据和表结构。
-- 提交表 judgment_submissions：status 只有 pending_teacher / approved / rejected；通过时才在同一事务里调 judgments 写说法。
-- submitter、group_id、decided_by 一律是账号编号（public_id，形如 u7f3a21），这里不存人名。
CREATE TABLE IF NOT EXISTS judgment_submissions (
    id               BIGSERIAL PRIMARY KEY,
    kind             TEXT NOT NULL CHECK (kind IN ('country', 'same_drug', 'same_company')),
    payload          JSONB NOT NULL,
    object_id        TEXT NOT NULL,
    other_id         TEXT,
    submitter        TEXT NOT NULL,
    group_id         TEXT NOT NULL,
    note             TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'pending_teacher' CHECK (status IN ('pending_teacher', 'approved', 'rejected')),
    submitted_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    decided_by       TEXT,
    decided_at       TIMESTAMPTZ,
    reject_reason    TEXT,
    judgment_id      BIGINT,
    expect_claim_id  BIGINT
);
-- 同对象同类（成对的不分先后）只许有一条待过：原子地挡住两个人同时点
CREATE UNIQUE INDEX IF NOT EXISTS uq_judgment_submissions_pending ON judgment_submissions
    (kind, LEAST(object_id, COALESCE(other_id, '')), GREATEST(object_id, COALESCE(other_id, ''))) WHERE status = 'pending_teacher';
CREATE INDEX IF NOT EXISTS idx_judgment_submissions_group ON judgment_submissions (group_id, status, id DESC);
CREATE INDEX IF NOT EXISTS idx_judgment_submissions_submitter ON judgment_submissions (submitter, id DESC);

-- 标注题：两个写法是不是同一个东西。known_answer 是已知答案（来自旧库人工合并），不给标注的人看。
CREATE TABLE IF NOT EXISTS label_items (
    item_id       BIGSERIAL PRIMARY KEY,
    item_key      TEXT NOT NULL UNIQUE,
    source        TEXT NOT NULL CHECK (source IN ('pending', 'known')),
    kind          TEXT NOT NULL,
    a             JSONB NOT NULL,
    b             JSONB NOT NULL,
    known_answer  TEXT CHECK (known_answer IN ('same', 'different')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS label_answers (
    id          BIGSERIAL PRIMARY KEY,
    item_id     BIGINT NOT NULL REFERENCES label_items (item_id),
    labeler     TEXT NOT NULL,
    group_id    TEXT NOT NULL,
    answer      TEXT NOT NULL CHECK (answer IN ('same', 'different', 'unsure')),
    note        TEXT NOT NULL DEFAULT '',
    labeled_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (item_id, labeler)
);
CREATE INDEX IF NOT EXISTS idx_label_answers_group ON label_answers (group_id, item_id);
CREATE TABLE IF NOT EXISTS label_decisions (
    item_id     BIGINT PRIMARY KEY REFERENCES label_items (item_id),
    decided_by  TEXT NOT NULL,
    answer      TEXT NOT NULL CHECK (answer IN ('same', 'different', 'unsure')),
    decided_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- 标注三张表只追加：不许改、不许删（同说法表的做法）
CREATE OR REPLACE FUNCTION label_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'label tables are append-only';
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS trg_label_items_append_only ON label_items;
CREATE TRIGGER trg_label_items_append_only BEFORE UPDATE OR DELETE ON label_items FOR EACH ROW EXECUTE FUNCTION label_append_only();
DROP TRIGGER IF EXISTS trg_label_answers_append_only ON label_answers;
CREATE TRIGGER trg_label_answers_append_only BEFORE UPDATE OR DELETE ON label_answers FOR EACH ROW EXECUTE FUNCTION label_append_only();
DROP TRIGGER IF EXISTS trg_label_decisions_append_only ON label_decisions;
CREATE TRIGGER trg_label_decisions_append_only BEFORE UPDATE OR DELETE ON label_decisions FOR EACH ROW EXECUTE FUNCTION label_append_only();
