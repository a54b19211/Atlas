-- V038 — 赛道测量表（M14）。每份普查快照全量算一遍：赛道 × 量 × 季度一行；trials 那行带成员登记号清单（算账单）。
-- 同一份快照重算是替换（先删后插），换新快照是新增，旧的保留。写入见 core_engine/measures.py，接口见 api/routers/tracks.py。

CREATE TABLE IF NOT EXISTS atlas_measures (
    track_id      TEXT          NOT NULL,
    track_version TEXT          NOT NULL,
    measure       TEXT          NOT NULL,
    period        TEXT          NOT NULL,              -- 如 2024Q2
    pull_id       INTEGER       NOT NULL,              -- 所用普查快照
    value         NUMERIC(14,4) NOT NULL,              -- 计数和 share 同放一列，接口里计数转整数
    members       JSONB,                               -- 只有 measure 为 trials 的行有：登记号清单（升序），没有成员是 []
    computed_at   TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
    PRIMARY KEY (track_id, pull_id, measure, period)
);
CREATE INDEX IF NOT EXISTS idx_atlas_measures_series ON atlas_measures (track_id, measure, period);
