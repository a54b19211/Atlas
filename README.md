# Atlas —— 医药知识图谱

Atlas 把资料库（fabric）里洗好的文档变成一张审核过的知识图谱：
用大模型从文档里抽实体和关系，和已有实体对上号（消歧），人和 Agent 审核，审核通过的再同步到 WeKnora 的 Neo4j。

Atlas 只**读** fabric，不往 fabric 写任何东西。采集、清洗、存档都是 fabric 的事。
底子是原来人工审核图谱的代码（含分级置信度路由 `disambiguation/routing.py`），从旧的大一统仓库里拆出来。

## 几个部分

| 目录 / 文件 | 做什么 |
|---|---|
| `pull/` | 常驻服务：从 fabric 拉文档到 `documents` 表（本地缓存），过白名单和质量门槛；管理接口 `api/routers/pull.py` |
| `ops/` | 部署样例（systemd 单元 `atlas-pull.service`） |
| `flows/` | 抽取：分块 `chunking.py`、提示词 `extraction_prompts.py`、实体类型 `entity_schemas.py`、流程 `extraction_flow.py`、任务队列 `extraction_worker.py` / `extraction_rq_job.py` |
| `disambiguation/` | 消歧：强 ID → 别名 → 类型规则 → 向量召回 → Reranker 精排 → 分级路由 |
| `db/` | 表结构 `models.py`、所有读写 `repository.py`、Agent 运行记录 `agent_run_repo.py`、审核计数监听 `review_listeners.py` |
| `core_engine/` | 大模型和 Embedding 调用 `cloud_api_client.py`、Agent `agents/` + `agent_runner.py`、WeKnora 图同步 `weknora_graph_client.py`、抽取队列 `task_queue.py` |
| `api/` | 后端接口（FastAPI）：文档、抽取、审核、Agent、WeKnora |
| `frontend/` | 审核页面（Vue 3 + Element Plus） |
| `migration/` | 建表迁移 `python -m migration.migrate` |
| 下文「代码地图」一节 | 代码地图，含实体类型和判定标准 |

## 一条文档怎么走

```
fabric /api/fabric/changes + /clean-text
  → pull/ 过两道关（来源/类型白名单、质量门槛）后写 documents（extraction_status=pending）
  → 触发抽取（页面或 POST /api/extraction/trigger/pending）
  → 分块 → 大模型抽实体/关系 → 校验 → 消歧 → 写 extracted_entities / entity_relations
  → 人工或 Agent 审核（通过的进实体字典 entity_dict，字段冲突进 entity_merge_queue）
  → 同步到 WeKnora 的 Neo4j（页面“Neo4j”或 /api/weknora/graph/sync-all）
```

消歧的几步（`disambiguation/engine.py`）：强 ID（股票代码、CAS、试验号等）和别名精确匹配直接链接；
类型规则、向量召回 + Reranker 只给候选；最后 `routing.py` 按置信度和“已核实”标记分流：高的自动链接，中间的给人看，低的当新实体。

## 怎么装

要 Python 3.12、Node 18+、PostgreSQL（带 pgvector 扩展）；用 Redis 队列时还要 Redis。

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env            # 填库、fabric、大模型、WeKnora 的地址和密钥
.venv/bin/python -m migration.migrate      # 建表（--list 看状态）
cd frontend && npm install
```

## 怎么跑

```bash
.venv/bin/python -m pull.service               # 拉取常驻服务（--once 只跑一轮；部署用 ops/atlas-pull.service）
.venv/bin/uvicorn api.main:app --port 8100      # 后端
cd frontend && npm run dev                      # 页面 http://localhost:5174（代理到 8100）
```

抽取队列默认 `TASK_QUEUE_BACKEND=memory`（在后端进程里跑，重启丢任务）。
改成 `redis` 后要另起 worker：`rq worker extraction --url $REDIS_URL`。
后端重启不会清队列、不会重置在途任务；暂停/恢复抽取看 `/api/extraction/pause`、`/resume`。

跑测试：`.venv/bin/python -m pytest`（全是假库假模型，不连任何服务）。

## 从 fabric 读什么

只用 fabric 的公开读接口，凭据放 `Authorization: Bearer $FABRIC_READ_TOKEN`：

- `GET /api/fabric/changes?source_id=&is_demo=false&after=<序号>&limit=100`：某来源在序号之后新存的版本，按序号翻页。
- `GET /api/fabric/clean-text?source_id=&is_demo=false&mode=current&cutoff=<时间>&quality=true&version_ids=...`：清洗正文、画像和质量分。
- `GET /api/fabric/versions/{version_id}`：按需请求时取单个版本。

写进 `documents` 的字段：

| documents | 来自 fabric |
|---|---|
| `uuid` | 由 `来源 + 记录号` 算出的固定 uuid（同一条记录的新版本覆盖旧的） |
| `fabric_version_id` | 版本号 `version_id` |
| `raw_content` | 清洗正文 `clean.text`；还没洗好就用版本自带的 `clean_text` |
| `title` / `source_url` | 同名字段 |
| `source_site` | `source_id` |
| `publish_date` | `source_published_at.value`，没有就 `event_time.value` |
| `doc_type` / `category` | 画像的 `doc_type` / `doc_category`；没画像时 `doc_type` 用 `record_kind` |
| `language` | `clean.language` |
| `crawl_timestamp` | `first_seen_at` |

白名单在 `atlas_pull_whitelist`，质量门槛、间隔、暂停在 `atlas_settings`，都用 `/api/pull/*` 管理接口改（`Authorization: Bearer $ATLAS_ADMIN_TOKEN`，改动记进 `atlas_admin_log`）；
`POST /api/pull/request` 按版本号拉进来（绕过白名单），给雷达和人工用。
拉到哪个序号记在 `fabric_pull_state` 表，一页文档和序号在同一个事务里写，中途断了下次接着拉。
正文变了的文档会把 `extraction_status` 改回 `pending` 等重新抽取（旧的抽取结果保留，和“重新抽取”按钮一样）。

## 全球药物试验（M53）

把底账里 ClinicalTrials 现行版本中的干预性药物试验（干预类型含药物、生物制品、基因治疗）都建成试验对象，带试的药、治的病、申办方；申办方国家和普查重算同一条判法（只看名字问模型）：普查盘外的标"模型判定未复核"，判成中国的标"需复核"、复核前不算中国；不改普查盘和申办方表。

- `scripts/atlas.sh run core_engine.global_trials scan --full --confirm-quiet`：读 fabric 全量，摘要存暂存表，打印试验数。读之前要确认不在 M42、M43 写库的时段；禁读标记文件 `/data/tmp/fabric-quiet-hold` 在就不读（运行中每 20 页复查）。
- `... global_trials apply [--redo]`：暂存 → 对象和说法，标"在不在普查盘里"，判普查盘外申办方的国家，打印汇总；不读 fabric，药名规则变了用 `--redo` 重洗。
- `... global_trials update --confirm-quiet`：每周增量（按发布序号读 `/changes`），排在每周普查之后。`status` 只看汇总。
- 限量、页间隔、标记文件路径在 `ontology/global_trials.json`；表在 V030；接口 `GET /api/global-trials/summary`、`/api/global-trials/{nct}`。

## 注意

- 来源权威度和合并优先级（`core_engine/agent_config.py`、`db/repository.py` 的 `_SOURCE_PRIORITY`）是按旧站点名写的，
  fabric 的 `source_id` 和旧名不一样的地方要对一下。
- `.env` 有密钥，不要提交。

## 代码地图

按一条文档走过的顺序列文件、函数和表。先读 1–4，测试（`tests/`）不用读。

### 1. 文档进来：`pull/`

- `service.py` 的 `run_forever` 按 `atlas_settings` 的间隔/暂停/立即跑循环，每轮 `run_round` 对白名单里启用的来源调 `fabric.py` 的 `pull_source`；SIGTERM 干净退出。
- `pull_source` 翻 `GET /api/fabric/changes`，每页再取 `clean-text?quality=true`，`filter_page` 过两道关（`allowed_by_whitelist`、`allowed_by_quality`），用 `map_document` 变成 `documents` 的字段。
- `store.py` 的 `save_page` 一页一个事务：写 `documents`（按 `document_uuid(来源, 记录号)` 一行）和 `fabric_pull_state`（序号、最新序号、跳过数）。
- 管理接口 `api/routers/pull.py`（口令 `api/admin_auth.py`）：白名单、质量门槛、状态、暂停/恢复/立即跑、按需请求 `request_versions`。
- 表：`documents`（本地缓存，`fabric_version_id` 记版本）、`fabric_pull_state`、`atlas_pull_whitelist`、`atlas_settings`、`atlas_admin_log`。

### 2. 抽取：`flows/`

- 入口：`api/routers/extraction.py` 的 `/trigger`、`/trigger/pending`、`/re-extract/{uuid}` → `flows/extraction_flow.py` 的 `run_extraction_for_uuids` / `run_extraction_batch`，把 uuid 交给队列。
- 队列：`flows/extraction_worker.py`（memory：线程；redis：RQ 队列 `extraction`，作业函数 `flows/extraction_rq_job.py` 的 `extraction_job`）；`core_engine/task_queue.py` 管暂停标志和队列读数，读不到就明确报错，不当成 0。
- 一篇文档：`extract_single_document`
  1. `flows/chunking.py` 的 `split_document` 分块（表格块单独切）；
  2. `flows/extraction_prompts.py` 的 `get_extraction_prompt` 按来源组 prompt，`core_engine/cloud_api_client.py` 的 `qwen_extract_structured` 调模型；
  3. `_parse_chunk_output` 按 `flows/entity_schemas.py`（实体类型）和 `VALID_RELATION_TYPES`（关系类型）白名单校验，`_model_data` 去掉模型给的下划线键；
  4. `_merge_chunks` 跨块去重、重排关系下标；
  5. 消歧（下一节）；
  6. 全局写锁后 `db/repository.py` 的 `insert_extraction_result` 一个事务写 `extracted_entities`、`entity_relations`，更新 `documents.extraction_status`（`pending → queued → processing → done / failed / no_entity`）。
- 实体类型和判定标准见第 9 节；字段定义在 `flows/entity_schemas.py`，抽取规则和 few-shot 在 `flows/extraction_prompts.py`。

### 3. 消歧：`disambiguation/`

`engine.py` 的 `disambiguate_entities` 对每个实体调 `disambiguate`：

| 步 | 在哪 | 结果 |
|---|---|---|
| 1 强 ID | `rules.py` 的 `match_strong_id`（`STRONG_ID_FIELDS`：股票代码、CAS、靶点基因、试验号、批准文号、通路 ID） | 命中就直接链接 `dict_id` |
| 2 别名 | `db/repository.py` 的 `lookup_alias`（先用 `normalizer.py` + `normalization_rules.py` 规范化名字，盐型、公司后缀等） | 命中就直接链接 |
| 3 类型规则 | `rules.py` 的 `match_by_entity_rules`（Company / Drug / Target） | 候选 |
| 4 向量召回 | `search_similar_entities`（pgvector 余弦，带 `is_verified`） | 候选集 |
| 5 精排 | `llm_ranker.py` 的 `rank_with_reranker`（BGE Reranker；返回不合法当失败）；`rank_with_llm` 备用 | 候选 / 模糊 / 新实体 |
| 6 路由 | `routing.py` 的 `route_decision`：按置信度分级，已核实（`is_verified`）的才能自动链接 | 自动 / 人工 / 新实体 |

消歧过程写在 `entity_data["_disambig"]`，审核页面用它显示候选。

### 4. 审核：`api/routers/review.py` + `db/repository.py`

- 实体：`approve_entity_with_alias_writeback`（合并 `canonical_data`、回写别名和 embedding、按 `dict_id` 去重）、`reject_entity`、批量接口；同一 `dict_id` 第二次命中自动置 `auto_approved`。
- 关系：`approve_relation`、`reject_relation`、批量接口。
- 字段冲突：多来源字段不同进 `entity_merge_queue`，`resolve_merge` / `batch_resolve_merges` 裁决（只处理未解决的、锁行）。
- 身份合并：`merge_entities`（写 `entity_merge_log` 前后快照）、`rollback_merge`；Agent 提的合并进 `entity_identity_merge_proposal`，人确认。
- 计数：`db/review_listeners.py` 监听审核状态变化，`db/review_lifecycle.py` 的 `recalc_document_state` 重算 `documents.pending_entity_count / total_entity_count`。
- 日志：`review_log`（审核前后）、`operation_log`（写操作）。

### 5. Agent：`core_engine/agent_runner.py` + `core_engine/agents/`

`get_agent_runner()` 是唯一入口，接口在 `api/routers/agent.py`：

| Agent | 文件 | 做法 |
|---|---|---|
| 实体审核 | `agents/entity_review.py` | 三步：有效性 → 类型 → 原文依据 |
| 关系审核 | `agents/relation_review.py` | 三步：端点 → 类型 → 原文依据 |
| 冲突裁决 | `agents/conflict_resolver.py` | ReAct，结果 keep_existing / accept_new / custom |
| 语义匹配 | `agents/semantic_matcher.py` | 两个字典实体是不是同一个 |
| 合并消歧 | `agents/entity_merge.py` | 把抽出的实体链到字典，SSE 推送推理过程 |

工具在 `core_engine/agent_tools/`（查库、联网搜索、类型规则、提交决策），提示词 `agents/prompts.py`，阈值和来源权威度 `agent_config.py`。
每次运行写 `agent_run`（`db/agent_run_repo.py`），前端 `ReasoningTimeline` 显示步骤。

### 6. 同步到 WeKnora 的 Neo4j：`core_engine/weknora_graph_client.py`

接口 `api/routers/weknora.py` 的 `/graph/*`：先 `entity_dict` 镜像，再实体，再关系，可分步或 `/graph/sync-all`。
状态在 `entity_dict.weknora_sync_status` 和 `extracted_entities / entity_relations.weknora_graph_status`（`pending / pushed / failed`）。
同一个实体用字典 id 当幂等键，重复同步只更新。

### 7. 页面：`frontend/src/`

`router/index.ts` 列了全部页面：总览 `PipelineOverview`、文档 `DocumentList / DocumentDetail`、单篇审核 `ReviewWorkbench`、
批量审核 `BatchReviewWorkbench`、图谱审核 `GraphReview`、实体合并 `EntityMerge / MergeWorkbench`、字段冲突 `FieldConflict`、
身份合并提案 `IdentityMergeProposals`、Agent `AutoReviewDashboard / DocumentReview`、`Neo4jManager`、`WeknoraManager`。接口封装在 `src/api/`。

### 8. 表和迁移

`db/models.py` 是表结构，`migration/versions/V0xx__*.sql` 是建表和改表（`migration/migrate.py` 按版本号执行一次）；`db/schema.sql` 是早期的一份全表 SQL，只作参考。

表：`documents`、`fabric_pull_state`、`atlas_pull_whitelist`、`atlas_settings`、`atlas_admin_log`、`entity_dict`、`entity_aliases`、`extracted_entities`、`entity_relations`、`review_log`、
`operation_log`、`entity_merge_queue`、`entity_merge_log`、`entity_identity_merge_proposal`、`agent_run`、`schema_migrations`。
约定：软删除（`is_deleted`）、不用外键，关联由 `repository.py` 的事务保证。

### 8b. 图（M54）

图数据库是 Atlas 名下单独起的一份 Neo4j 社区版（容器，只读，只绑本机 17687，和 WeKnora 那份分开），**只由建图命令生成**：从骨架表的某一版加说法表整份重建，导成 CSV 再用 `neo4j-admin` 离线导入，切换就是改软链接、重启服务。雷达不连图，只经 `/api/graph/...`。

```
scripts/atlas.sh run core_engine.graph_build build --skeleton 3.2      # 整份重建一份新图（状态 built），打印点线数、没建的、按规则不画的、未接入的
scripts/atlas.sh run core_engine.graph_build diff <build_id>           # 和在用的那份比
scripts/atlas.sh run core_engine.graph_build switch <build_id> --confirm "说明"   # 切换（起不来自动回滚）；purge 清 retired 的；status、audit
scripts/atlas.sh run core_engine.graph_query adhoc --file q.cypher     # 临场只读查询，语句和结果存档，只给探索用
```

接口：`/api/graph/drugs/{名字或key}/peers`（同靶点还有谁，同一个基因符号的几个节点合并；ADC 的载荷、抗体的 Fc 受体不算靶点）、`/orgs/{...}/activity`、`/drugs/{...}/timeline`；`phase3-history` 等 M11 定口径。每个响应带建图日期、骨架版本，每一行带各步出处。规则在 `ontology/graph.json`；服务模板在 `ops/atlas-graph.service`（装之前项目经理批）。

### 已知的坑

- 交叉验证自动通过（第二次命中同一 `dict_id` 就 `auto_approved`）没有置信度门槛，可能放过误合并。
- 向量召回要有效的 Embedding 密钥，没有时只剩第 1–3 步在起作用。
- `memory` 队列重启丢任务；正式跑用 `redis` + `rq worker extraction`。
- CORS 现在允许 `*`，对外开放前要收紧。

### 9. 实体类型和判定标准

16 类，抽取、审核、消歧共用这一套（字段在 `flows/entity_schemas.py`）。

| 大类 | 类型 | 命名锚点 |
|---|---|---|
| 实体型：身份稳定，要跨文档对齐，是消歧主对象 | Company（受监管的经营/机构实体）、Drug、Target、Indication、Pathway、Compound（中药活性成分/化学单体）、TCMFormula（方剂/饮片） | 完整官方名、INN 通用名、HGNC 符号、ICD/MeSH 名、通路标准名 |
| 事件/实例型：每次都是新实例，天然 new_entity | ApprovalEvent、SafetyEvent、RecallEvent、DealEvent、Policy、ClinicalTrial、DevelopmentProject | 主体 + 事件类型；ClinicalTrial 用 NCT/CTR 注册号，没号时用试验代号或整句标题 |
| 附属型：挂在别的实体上 | DealItem（挂 DealEvent，HAS_ITEM）、TrialIndication（挂 ClinicalTrial，EVALUATES，`注册号-适应症-分期`） | — |

总原则：类型表达「它是什么」，不表达「它在什么语境里」。同一本体在哪都是同一类型（疾病不论是适应症还是不良反应语境都是 Indication），语境用关系表达（`TREATS`、`CAUSES`）。

要点：

- **Company**：独立法人不合并（母子公司各自成实体）；品牌/集团简称归母公司；内设机构独立于母机构。
- **Indication**：只收疾病本体。症状、体征、检验异常（MedDRA PT，如 QT 延长）不成实体，并入安全事件的「事件内容」段。「X 引起的 Y」：同一 X 对应 ≥2 个 Y 时保留细分，只对应 1 个时归约到 X。多主体罗列是噪声。
- **SafetyEvent**：`涉事主体-事件内容(选填)-事件类型`，主体不限于药品；事件类型 7 种：不良反应、不良事件、安全警示、黑框警告、说明书修订、风险提示、上市后监测。内容段源文没写就不写。召回/撤市归 RecallEvent；监督检查、抽检不合格、整改是噪声；没有主体的泛称是噪声。
- **RecallEvent**：优先用召回编号（如 FDA `D-xxxx-xxxx`），没有时用 `主体 + 召回`。
- **ClinicalTrial**：有注册号最好；试验代号、申办方方案号、`A vs B` 式整句标题都是合格实体（只是命名不合规，补别名，不降为噪声）；`临床试验`、`一项III期研究`、`Trial-Indication` 这类泛称和字段拼接是噪声。
- **事件后缀分流**：`-注销/-批准文号/-批准` → ApprovalEvent；不良反应等 7 种 → SafetyEvent；`-召回/-撤市` → RecallEvent；`-飞行检查/-不合格/-整改` 和 `-公告/-通告/-通知/-名单/-通报`（文档标题切片）→ 噪声。
- **一律不抽**：泛称类别名、文献元数据、文档标题、字段名拼接、受理号/批准文号（试验注册号不算）、与医药无关的实体、辅料溶媒。能唯一指代一个具体东西的是实体，只是流水号或字段值的是噪声。
- **命名**：禁止「该药」「这家公司」这类模糊名；Drug/Target/Indication/Pathway 必填 `name_en`，中英名互作别名；剂型后缀（片、胶囊）要规范，复方不拆。

**PrimeKG 锚点**：库里导入了 PrimeKG 的 4 类节点约 5.5 万个（Drug 来自 DrugBank、Indication 来自 MONDO、Target 来自 NCBI Gene、Pathway 来自 Reactome），`canonical_source='primekg'`、`is_verified=true`，只导了节点，没导关系边。监管文档里没有这些外部 ID，抽出来的实体只能靠名字规范化 + 语义对齐连到它们；目前对齐率还是 0，`is_verified=true` 实际上等于「来自 PrimeKG」。

## 药对象返工（M52）

- `scripts/atlas.sh run core_engine.drug_recheck merge-rule [--apply]`：只出现在 trial.studies 的老路子药，去掉剂型和剂量后名字和 M10 建的对象完全相同才并（`drug.identity`，step=merge_rule，原对象留着）；不相同的只列出来。默认只读。
- `... drug_recheck name-judge [--run]`：按名字建的药对象各问一次自建模型"是不是一个具体的药名"，记 `drug.name_check`（drug_name / not_drug_name / unsure，标模型判定）；`ontology/drug_name_words.json` 的短词表直接判。不带 `--run` 只数调用次数。`sample --n 100 --out 文件.csv` 抽样给人看。
- `... drug_recheck tidy-names [--apply]`：研发代号对象的名字去剂型、剂量后缀（编号不动；--apply 会改 `atlas_objects.name`，旧值在输出里留底）。`possible-same` 记"可能是同一个，待人核"（MIL62/MIL162），`dirty-codes` 只列清单。
- `... core_engine.drug_approval run --confirm-quiet [--apply]`：读 fabric 里的化学药品目录集，用英文药名对药对象，记 `drug.approval_no`。读之前同全球试验：确认不在写库时段、禁读标记文件。
- "药多少个"数去重后的：不是药名的不数；并到别的药对象上的不数；几个对象挂到底图上同一个药的只数一个（单独一个对象挂上去的照数）。在 `/api/inventory/counts` 里，`drugs_detail` 有各项。
- `... drug_recheck fix-extraction [--apply]`（旧代号对象指向抽取修正后的新对象）、`name-aliases [--apply]`（括号里的叫法记成别名，名字不动）。
- NCI 术语库、ChEMBL 放 `/data/reference/`（`ontology/drug_identity.json` 的 `pubdb.base_dir`），用 `core_engine.public_db import --file` 读本地文件。

## 认药的自动和候选（M52，按 M68 总规矩，12-02）

- 自动连只有三类：硬编号（公开库编号、规范化后的研发代号）、整名全等、去剂型词和成盐写法后全等（成盐词表固定在 `ontology/drug_identity.json` 的 `salt_words`，剂型词同文件）；老路子药去剂型剂量后同名并（`drug_recheck merge-rule --apply --by 谁`，说法里记 by、at、规则名、批次；`unmerge-rule --by --note [--object]` 撤销，追加不删）。
- 只出候选、不自动连：底图几个节点可能是同一个药（hydrate_or_salt、rxnorm_ingredient，转人工并带候选）、登记库别名栏并排写的名字（写 `drug.possibly_same` 待人核）。
- 转人工、检查驳回、节点候选都进 M60 等人核清单（`/api/judgments/pending?kind=drug_link`）；人在 `POST /api/judgments/link-drug` 定认到哪里，可撤销。
- `core_engine.drug_identity spot-check [--n 200] [--out 文件.csv]`：硬编号、整名全等、去盐、规则并四层各抽 200 条给人看，每层连错不超过 1 条才算过。
