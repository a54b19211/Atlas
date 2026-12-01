-- V063 — M61：中文通用名对药的对子表。官方"中文名—英文名"对子（登记平台、化学药品目录集、受理信息括号里写代号的），
-- 每对一行：清洗后的中文主名、盐、剂型、英文名、出处（来源、记录号、版本号、原文）、处理状态、对到的药对象。
-- 可整张重建（派生表）：core_engine/cn_generic.py run --apply 重读来源后按唯一键写入。说法（drug.name_cn、app.drug_cn 等）不用迁移。
-- status：matched、new、pending_multi（一个中文名对出两个药）、pending_ambiguous_en（英文名一名多药）、
--         skipped_combo、skipped_not_drug、skipped_code_name、bad_pair、unresolved
CREATE TABLE IF NOT EXISTS atlas_cn_pairs (
    pair_id          BIGSERIAL PRIMARY KEY,
    cn_full          TEXT NOT NULL,
    cn_main          TEXT NOT NULL,
    salt             TEXT,
    forms            JSONB NOT NULL DEFAULT '[]',
    en_raw           TEXT NOT NULL,
    en_key           TEXT NOT NULL,
    en_alias         JSONB NOT NULL DEFAULT '[]',
    source           TEXT NOT NULL,
    source_record_id TEXT NOT NULL DEFAULT '',
    version_id       TEXT,
    quote            TEXT,
    status           TEXT NOT NULL,
    drug_object_id   TEXT,
    anchor           TEXT,
    reason           TEXT,
    first_seen       DATE NOT NULL DEFAULT CURRENT_DATE,
    last_seen        DATE NOT NULL DEFAULT CURRENT_DATE,
    UNIQUE (cn_full, en_raw, source, source_record_id)
);
CREATE INDEX IF NOT EXISTS atlas_cn_pairs_main_idx ON atlas_cn_pairs (cn_main);
CREATE INDEX IF NOT EXISTS atlas_cn_pairs_status_idx ON atlas_cn_pairs (status);
