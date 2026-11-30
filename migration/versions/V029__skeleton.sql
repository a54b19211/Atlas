-- V029 — M51：图谱骨架（OptimusKG）按版本存进 Atlas 库的骨架表。写入见 core_engine/skeleton.py。
-- 不改任何已有的表。不导进图数据库（那是 M54）。骨架名、版本从版本表带出，边表只放骨架自己的边。

CREATE TABLE IF NOT EXISTS atlas_skeleton_versions (
    version_id    BIGSERIAL   PRIMARY KEY,
    name          TEXT        NOT NULL,                    -- OptimusKG
    version       TEXT        NOT NULL,                    -- 3.2
    dataset_doi   TEXT        NOT NULL,
    license       TEXT        NOT NULL,
    downloaded_at TIMESTAMPTZ,
    source_dir    TEXT,
    manifest      JSONB       NOT NULL DEFAULT '{}'::jsonb,   -- 下载记录：每个文件的大小、官方 md5、本地 sha256
    rules_version TEXT,                                    -- 用的 ontology/skeleton.json 版本
    status        TEXT        NOT NULL CHECK (status IN ('imported', 'ready', 'active', 'previous', 'retired')),
    counts        JSONB       NOT NULL DEFAULT '{}'::jsonb,
    loaded_at     TIMESTAMPTZ,
    activated_at  TIMESTAMPTZ,
    UNIQUE (name, version)
);
-- 同一时刻最多一个在用、一个上一版
CREATE UNIQUE INDEX IF NOT EXISTS uq_atlas_skeleton_active   ON atlas_skeleton_versions ((TRUE)) WHERE status = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS uq_atlas_skeleton_previous ON atlas_skeleton_versions ((TRUE)) WHERE status = 'previous';

CREATE TABLE IF NOT EXISTS atlas_skel_nodes (
    version_id              BIGINT  NOT NULL REFERENCES atlas_skeleton_versions(version_id),
    node_id                 TEXT    NOT NULL,              -- 骨架自己的节点编号，原样
    kind                    TEXT    NOT NULL CHECK (kind IN ('drug', 'gene', 'disease', 'pathway')),
    id_scheme               TEXT    NOT NULL,              -- chembl / drugbank / rxnorm / ensembl / ncbigene / efo / mondo / oba / orphanet / reactome …
    id_value                TEXT    NOT NULL,
    name                    TEXT,                          -- 有 2,699 个药节点没有名字
    symbol                  TEXT,                          -- 基因符号
    node_type               TEXT,                          -- 药的类型（骨架里 DrugBank 编号的药都没有）
    eligible_for_indication BOOLEAN NOT NULL DEFAULT TRUE, -- OBA 性状节点为假，不参加"适应症连疾病"
    xrefs                   JSONB   NOT NULL DEFAULT '{}'::jsonb,   -- 节点属性里带的其他库编号
    props                   JSONB   NOT NULL DEFAULT '{}'::jsonb,   -- 其余属性原样（大块字段不存，见 ontology/skeleton.json 的 props_drop）
    PRIMARY KEY (version_id, node_id)
);
CREATE INDEX IF NOT EXISTS idx_skel_nodes_scheme ON atlas_skel_nodes (version_id, kind, id_scheme, id_value);
CREATE INDEX IF NOT EXISTS idx_skel_nodes_symbol ON atlas_skel_nodes (version_id, symbol) WHERE symbol IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_skel_nodes_name   ON atlas_skel_nodes (version_id, lower(btrim(name))) WHERE name IS NOT NULL;

CREATE TABLE IF NOT EXISTS atlas_skel_aliases (
    version_id   BIGINT NOT NULL REFERENCES atlas_skeleton_versions(version_id),
    node_id      TEXT   NOT NULL,
    alias_norm   TEXT   NOT NULL,                          -- objects.normalize_name 之后的写法
    alias        TEXT   NOT NULL,
    alias_kind   TEXT   NOT NULL,                          -- name / synonym / trade_name / symbol / symbol_synonym / name_synonym
    alias_source TEXT,                                     -- 骨架给的同义词来源（基因的同义词带 source）
    source       TEXT   NOT NULL DEFAULT 'public_db',
    PRIMARY KEY (version_id, node_id, alias_norm)
);
CREATE INDEX IF NOT EXISTS idx_skel_aliases_norm ON atlas_skel_aliases (version_id, alias_norm);

CREATE TABLE IF NOT EXISTS atlas_skel_edges (
    version_id          BIGINT  NOT NULL REFERENCES atlas_skeleton_versions(version_id),
    edge_no             BIGINT  NOT NULL,                  -- 这个版本里的导入序号
    edge_kind           TEXT    NOT NULL CHECK (edge_kind IN ('drug_gene', 'pathway_gene', 'disease_disease', 'drug_disease', 'disease_gene')),
    src_id              TEXT    NOT NULL,                  -- 骨架文件里的 from（疾病—疾病：from 是上级）
    dst_id              TEXT    NOT NULL,                  -- to
    relation            TEXT,                              -- 关系类型，原样（大写）
    undirected          BOOLEAN NOT NULL DEFAULT FALSE,
    is_target           BOOLEAN,                           -- 只有药—基因边有值：关系类型是酶、转运体、载体为假
    explore_only        BOOLEAN NOT NULL DEFAULT FALSE,    -- 以后导疾病—基因时为真；写卡程序不读
    source_dbs          TEXT[]  NOT NULL DEFAULT '{}',     -- 骨架写的来源库名（直接说的）
    source_dbs_indirect TEXT[]  NOT NULL DEFAULT '{}',
    source_urls         JSONB   NOT NULL DEFAULT '[]'::jsonb,   -- 骨架给了才有，不补
    mechanisms          JSONB   NOT NULL DEFAULT '[]'::jsonb,   -- 作用机制描述
    conflict            BOOLEAN,                           -- 骨架的来源冲突标记，原样
    props               JSONB   NOT NULL DEFAULT '{}'::jsonb,   -- 其余字段原样（各来源各自的说法、原始记录号等）
    PRIMARY KEY (version_id, edge_no)
);
CREATE INDEX IF NOT EXISTS idx_skel_edges_src ON atlas_skel_edges (version_id, edge_kind, src_id);
CREATE INDEX IF NOT EXISTS idx_skel_edges_dst ON atlas_skel_edges (version_id, edge_kind, dst_id);

-- 骨架里同一个药的两个节点（M54 建图时从这张清单画线，边表里不放）
CREATE TABLE IF NOT EXISTS atlas_skel_same_drug (
    version_id       BIGINT NOT NULL REFERENCES atlas_skeleton_versions(version_id),
    chembl_node_id   TEXT   NOT NULL,
    drugbank_node_id TEXT   NOT NULL,
    name             TEXT   NOT NULL,
    status           TEXT   NOT NULL CHECK (status IN ('paired', 'id_conflict', 'ambiguous')),
    PRIMARY KEY (version_id, chembl_node_id, drugbank_node_id)
);
