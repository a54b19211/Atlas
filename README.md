# Atlas

## 这是什么

Atlas 是 BioRadar 里管"东西是谁、说了什么"的那一层：对象册（药、公司、试验、适应症等每一个"东西"一行，带稳定编号）、说法（关于对象的每一条事实，都带出处和来路）、图谱（从对象和说法整份建出来、只读的关系图），以及人的判断（人复核国别、确认两个药是不是同一个，写回成说法，可留痕可撤销）。
雷达不直接碰库和图，只通过 Atlas 的接口取数。资料来自 fabric（采集、清洗、存档归 fabric，Atlas 只读它）。

## 怎么跑

- 后端 `atlas-api`：FastAPI，监听 127.0.0.1:8100，用户级 systemd 单元（样例 `ops/atlas-api.service`，对应 `systemctl --user ... atlas-api`）。手工起：`uvicorn api.main:app --host 127.0.0.1 --port 8100`。
- 普查定时器 `atlas-census.timer`：每天北京时间 03:00 触发 `atlas-census.service`，重算普查盘，再接着重算申办方表。样例在 `ops/`，装法写在单元文件开头。
- 其余定时和常驻单元（`atlas-daily`、`atlas-pull`、`atlas-graph`）样例也在 `ops/`，是否启用看部署，装之前先看单元里的说明。
- 命令行统一走 `scripts/atlas.sh run <python 模块> [参数]`：加载环境文件后用仓库 `.venv` 执行 `python -m <模块>`，不打印任何变量。例：`scripts/atlas.sh run core_engine.census pull cn_drug_trials`。
- 审核页面在 `frontend/`（Vue 3 + Element Plus），`npm install` 后 `npm run dev`，代理到 8100。

## 配置在哪

环境文件 `~/.config/atlas/atlas.env`（权限 600，不进仓库）；`.env.example` 是键名模板。主要键名：

- 库：`DB_HOST`、`DB_PORT`、`DB_NAME`、`DB_USER`、`DB_PASSWORD`、`DB_POOL_SIZE`
- fabric：`FABRIC_API_URL`、`FABRIC_READ_TOKEN`
- 管理接口口令：`ATLAS_ADMIN_TOKEN`
- 大模型和向量：`LLM_API_KEY`、`LLM_API_BASE`、`LLM_MODEL_NAME`，`EMBEDDING_API_KEY`、`EMBEDDING_API_BASE`、`EMBEDDING_MODEL_NAME`、`EMBEDDING_DIMENSIONS`（另有 `EXTRACTION_LLM_*`、`RERANK_LLM_*` 可选）
- 队列：`TASK_QUEUE_BACKEND`、`REDIS_URL`、`EXTRACTION_CONCURRENCY`
- WeKnora：`WEKNORA_BASE_URL`、`WEKNORA_API_KEY`、`WEKNORA_KB_ID`
- 图库：`~/.config/atlas/atlas-graph.env`（一行 `NEO4J_AUTH`，由 `ops/atlas-graph.service` 读）

规则和参数类配置在 `ontology/*.json`（认药词表、图规则、全球试验限量和标记文件路径等）和 `config/settings.py`。

## 数据在哪

- 主库：开发服务器上的 PostgreSQL（带 pgvector），库名、地址见上面的 `DB_*`。现行表是 `atlas_` 开头的：对象册 `atlas_objects`、说法 `atlas_claims`、普查盘 `atlas_census_*`、申办方 `atlas_sponsors`、骨架 `atlas_skel_*`、全球试验 `atlas_global_trials`、地区 `atlas_org_regions`、建图记录 `atlas_graph_builds` 等。
- 库里还留着一批从旧系统带来的表（`documents`、`entity_dict`、`entity_aliases`、`extracted_entities` 等，抽取—审核旧流水线用）；现行对象册不依赖它们，清单见引用清单文档，主人已定清空内容、暂不删表。
- 公开库文件（NCIt、ChEMBL 等）放 `/data/reference/`，路径配在 `ontology/drug_identity.json` 的 `pubdb.base_dir`。
- 图库：单独起的 Neo4j 社区版容器（只读，只绑本机端口），数据目录 `/data/atlas-graph/active`（软链接，由 `core_engine.graph_build switch` 改）。图只由建图命令生成，不手改。
- 读 fabric 的大批量命令之前要确认不在写库时段；禁读标记文件 `/data/tmp/fabric-quiet-hold` 在就不读。

## 迁移怎么跑

```bash
scripts/atlas.sh run migration.migrate --list      # 看已执行/未执行
scripts/atlas.sh run migration.migrate             # 按版本号顺序执行 migration/versions/V*.sql，每个只执行一次
```

版本号全局唯一，新增迁移取当前最大号加一；已执行的迁移文件不要改。迁移记录在 `schema_migrations` 表。

## 消歧规矩（M68）

认药、认公司等的总规矩见卡 M68。一句话：自动连只认硬编号、官方出处对子、人确认过的写法；其余只出候选，进"等人核"清单，由人决定。实现在 `core_engine/drug_identity.py`、`core_engine/drug_recheck.py`、`core_engine/companies.py`，自动连的抽检用 `core_engine.drug_identity spot-check`。

认药的名字门（`ontology/drug_name_gate.json`、`disambiguation/name_gate.py`）：整名全等、去盐后全等两级，两头的名字都要先是"一个具体的药名"才比——剂量、给药方式、剂型、组别、给药计划、对照方案、药类名、复方、说明性长句不自动连，只出候选；NCI 里不是药类的概念、字典或底图里的垃圾名字不当连接目标。已写的不合格连接用 `drug_identity revoke-gate [--apply --by 谁] [--sample N --seed S]` 撤成候选（追加不删，记谁、哪天、哪条规则；先随机一小批，不取前 N 个）；`screen-new` 把新建药对象筛成不是药名/拿不准/还没核三类（只追加）；`spot-check [--simulate] --out` 出每层 200 条的抽检表，人判完用 `spot-record` 记结果，整名全等和去盐后全等的层记录过了（每层连错不超过 1 条）才许自动连。

**自动连按小类（M68，12-02 抽检不过关后）**：硬编号只指公开库登记编号（DrugBank、ChEMBL、NCI 编号）；研发代号降成规则候选里单独一小类（整名就是代号、别名表里有这种写法作旁证；去掉连字符不足 5 个字符的只出候选）。整名全等、去盐后全等按 来路（自己的名字 / 借了试验别名栏）× 目标（药库 / NCI 药类 / NCI 蛋白受体类）× 写法（单药 / 多药或说明性）分小类。每个小类单独抽 200 条，`spot-record --subclass --by-kind ai|teacher` 记账（记第几次），≤1 错才转自动连；AI 抽检通过的标"AI 抽检通过、待老师复看"（可先用，接口 `/api/inventory/counts` 的 `auto_link_audit` 带出来），老师从同一张表复看 30 条才算通过；同一小类三次不过归人核。过门算法：错加拿不准合起来 ≤1 才算过（`spot-record --unsure N`；漏记的用 `--supplement` 给最近一轮补记，不算新一轮）。`promote-eligible [--apply --by 谁] [--sample N --seed S]` 把抽检过关的小类转自动连（新写一条 matched，带 audit_state 和账的行号，只追加），`demote-subclass` 撤回到候选。NCI 概念只认药物类语义类型，蛋白、基因、受体、抗原、元素不当连接目标。中文通用名对药（`core_engine.cn_generic run [--apply] [--sample N --seed S --spot-out 抽检表.csv]`）只连"认上的药"（最新认药说法是 matched，含 AI 抽检通过待老师复看的和规则并的）；对上的药还没认上的组只出候选（状态 candidate），不写中文名、不连受理号和监管名单、不新建药对象。`/api/inventory/counts` 的 `drugs_detail.drug_linking` 给页面用：`linked`（认上的药）、`linked_ai_pass_pending_teacher`（其中 AI 抽检通过待老师复看）、`linked_teacher_passed`、`linked_merge_rule`（规则并的，页面算进"认上的药"，linked 口径不改）、`names_unchecked`（还没核的药名）、`names_unsure`。`revoke-layer --layer hard_id|exact|stripped` 把整层现存自动连撤成候选（要有"未过"的抽检记录，只追加，`restore-layer` 可撤销）；`spot-check --simulate --layers 前缀` 按小类出抽检表。人核清单（`kind=drug_link`）按写法去重、按用处排序（撤过头的带剂量真药、卡和命中、中国申办方三期、监管名单、其余），写出确认后同写法跟着连多少；带剂量的列去掉剂量后的候选。`screen-new`、`relabel-screen` 筛新建药对象的名字（长得像研发代号的标拿不准，"Comparator:"前缀先去掉再判）。

## 人工判断（M60）

人的判断是追加一条说法（`human.judgment`），读侧"最新一条算数"，所以不改旧数据。接口 `api/routers/judgments.py`，需要管理口令，复核人名随请求带上：

- 待核清单：`GET /api/judgments/pending?kind=country|same_drug|not_drug_name|same_company|drug_link`
- 写回：`POST /api/judgments/country`（复核国别）、`/same-drug`、`/same-company`、`/link-drug`（认到哪个药）
- 撤销：`POST /api/judgments/revoke`，再追加一条撤销说法，并把被盖掉的值原样再写一遍；后面又有判断盖在上面时先撤后面的，已撤过的不能再撤
- 查看：`GET /api/judgments/trail`（留痕）、`/impact/{kind}/{object_id}`（影响面）、`/object/{object_id}`（对象当前状态）

逻辑在 `core_engine/judgments.py`，新增一种判断只需加一个函数。

## 测试怎么跑

```bash
set -a; . ~/.config/atlas/atlas.env; set +a
.venv/bin/python -m pytest
```

需要加载环境文件：部分测试会用其中的库账号建一次性测试库（库名以 `atlas_test_` 开头），跑完删除，不碰正式库的数据。

## 目录说明

| 目录 | 内容 |
|---|---|
| `api/` | 后端接口（FastAPI）：对象、普查、全球试验、图、判断、地区、盘点等；旧的文档/抽取/审核/Agent/WeKnora 接口也在这里 |
| `core_engine/` | 现行主逻辑：对象册 `objects.py`、普查 `census.py`、申办方和公司 `companies.py`、全球试验 `global_trials.py`、认药 `drug_identity.py`、判断 `judgments.py`、地区 `regions.py`、骨架 `skeleton.py`、建图 `graph_build.py`、图查询 `graph_query.py`；另有旧流水线用的 Agent、WeKnora 客户端 |
| `ontology/` | 规则和词表（JSON） |
| `migration/` | 迁移执行器和 `versions/V*.sql` |
| `db/` | 表结构 `models.py`、读写 `repository.py` 等（旧流水线用） |
| `disambiguation/` | 消歧：硬编号、别名、候选、路由 |
| `flows/`、`pull/` | 旧流水线：从 fabric 拉文档、分块抽取（`atlas-pull` 单元已不常驻） |
| `config/` | 配置读取 |
| `ops/` | systemd 单元样例 |
| `scripts/` | `atlas.sh` 统一入口 |
| `frontend/` | 审核页面 |
| `tests/` | 测试 |

## 交接注意

- 合并代码后必须重启 `atlas-api`（`systemctl --user restart atlas-api`），并看一条新数据确认跑的是新代码；服务不会自己热加载，曾出现过跑着旧代码的情况。
- 带 `--confirm-quiet` 的命令读 fabric 前先确认不在 fabric 写库时段。
- 建图、切换图、清理旧图都走 `core_engine.graph_build`，切换会自动回滚起不来的新图。
- 环境文件、令牌、库口令不要写进仓库、日志或聊天。
