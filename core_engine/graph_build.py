"""
建图（M54）：从"骨架表的某一版 + 说法表"整份生成图。**全仓库唯一生成图的代码**：往 CSV 里写点和线，再用 neo4j-admin 离线导成一份
全新的数据目录（一份图一个目录），切换就是改软链接、重启服务。运行中的图服务是只读的，别处没有往图里写的入口（audit 命令查这一点）。

  build --skeleton <版本号或 version_id>   整份重建一份新图（状态 built），打印点数、线数、没建的、按规则不画的、未接入的、A1 三行差值
  diff <build_id>                          和在用那份按标签、按线类型比点数线数（不改任何状态）
  switch <build_id> --confirm "<说明>"      换到这一份，旧的在用改 previous，再旧的 retired；起不来自动回滚
  purge <build_id>                         只收 retired 的：逐文件删这一份的数据目录
  status                                   在用、上一版、建图日期、骨架版本、未接入
  audit [--bioradar 路径]                  A6：写图的语句只在这里；雷达仓库里搜不到图的连接地址

每个命令最后一行打印一行 JSON。规则在 ontology/graph.json（人写，有版本）。
线分两种：事实线（来路、出处、日期三样，缺来路或出处的不建）和结构线（同名对、疑似同一个：不算五种来路，出处写清单的名字）。
药门（产品 12-02）：药对象只有"最新一条认药生效、且最新一条名字过筛不是'不是药名'"的才进图，候选、新药一个不进（见 drug_gate）。
"""
import csv
import itertools
import json
import os
import random
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

from loguru import logger

from config.settings import APP

RULES_FILE = Path(__file__).resolve().parents[1] / "ontology" / "graph.json"
REPO = Path(__file__).resolve().parents[1]
CHUNK = 20000
TEXT_CAP = 2000  # 单个文本字段最长（机制描述这类），免得 CSV 行过长


def load_rules(path: Path = RULES_FILE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def data_root() -> Path:
    return Path(APP.GRAPH_DATA_ROOT)


# ── 小函数 ────────────────────────────────────────────────────────────
def phase_rank(phases, order: list[str]) -> int:
    """期别列表里最高的一期的位置；认不出的算 -1。"""
    ranks = [order.index(p) for p in phases or [] if p in order]
    return max(ranks) if ranks else -1


def max_phase(phases, order: list[str]) -> str:
    r = phase_rank(phases, order)
    return order[r] if r >= 0 else ""


def claim_date(row: dict) -> str:
    """线的日期：来源公布日，没有退事情发生日；都没有就空（单独计数，不拿写入日冒充）。"""
    d = row.get("source_date") or row.get("event_date")
    return d.isoformat() if isinstance(d, (date, datetime)) else (str(d) if d else "")


def _s(v) -> str:
    """CSV 里的文本：换行变空格、截断；None 变空串。"""
    if v is None:
        return ""
    return re.sub(r"\s+", " ", str(v)).strip()[:TEXT_CAP]


def _arr(items) -> str:
    """字符串数组：用分号隔开，元素里的分号换成逗号。"""
    return ";".join(_s(x).replace(";", ",") for x in items or [] if _s(x))


def mesh_ids_of(xrefs: dict) -> list[str]:
    out = []
    for v in (xrefs or {}).get("xrefs") or []:
        if isinstance(v, str) and v.upper().startswith("MESH:"):
            out.append(v.split(":", 1)[1].strip())
    return out


def is_payload_edge(mechanisms, symbol_hit: bool, rules: dict) -> bool:
    """M24 靶点小件裁定第 3 条：ADC 药的边，机制描述是载荷那几种之一；没有机制描述的，基因属于这几种描述指向过的基因。"""
    wanted = rules["not_target"]["payload_mechanisms"]
    texts = [str(m).strip().lower() for m in mechanisms or []]
    if texts:
        return any(w in t for t in texts for w in wanted)
    return symbol_hit


def is_fc_effector(source_dbs, symbol: str, rules: dict) -> bool:
    """第 4 条：抗体类药连着 Fc 受体或补体 C1q，而且来源只有 DrugBank。来源里有 Open Targets 的是真靶点，照留。"""
    nt = rules["not_target"]
    return bool(source_dbs) and set(source_dbs) <= set(nt["fc_effector_only_source"]) and any(re.search(p, symbol or "") for p in nt["fc_effector_symbol_patterns"])


def resolve_identity(oid: str, identity: dict, skel_drugs: set, depth: int = 0, not_drug: frozenset | set = frozenset()) -> str | None:
    """药对象 → 图里的药点的 key。M52 的 drug.identity 说法：anchor 是骨架药的指向骨架节点（同名对两个节点时取第一个），
    指向另一个对象的跟过去（最多五跳），其余（new、human、没有说法、骨架节点不存在）就是它自己。
    只认 status=matched 的说法：候选（human）就算带了骨架锚点也不算连上（预检问题乙）。
    一路上碰到不是药名的对象（not_drug 里的）返回 None：不进图。"""
    if oid in not_drug:
        return None
    value = (identity.get(oid) or {}).get("value") or {}
    anchor = value.get("anchor") or {}
    kind = anchor.get("type") if value.get("status") == "matched" else None
    if kind == "skeleton":
        for nid in anchor.get("node_ids") or []:
            if nid in skel_drugs:
                return nid
    elif kind == "object" and depth < 5:
        target = anchor.get("object_id")
        if target and target != oid:
            return resolve_identity(target, identity, skel_drugs, depth + 1, not_drug)
    return oid


# 第一次建图的药门（产品 12-02："不是药名的不进图，候选也不进"；外部顾问 12-02 有条件通过后的终版口径，
# 见 /data/docs/开发线-2号/T1-07/不是药名-出图口径-终版.md）。只改首版图的建图口径，库里的判定、对象、原件一概不改。
# 最新一条判"不是药名"的药对象分三类，都不进图，分开报数：明确排除 / 暂缓进图（待核）/ 不建成一个药（整句含具体药名）。
# 唯一例外：只有模型判"不是药名"、而认药是硬编号、官方对应或人核生效的（不是只靠规则归并），照常进图。
NAME_CHECK_PREDICATE = "drug.name_check"
EXCLUDE, DEFER, NOT_ONE = "明确排除", "暂缓进图", "不建成一个药"
GATE_TEST = f"药不进图：{EXCLUDE}：测试对象"
GATE_SHORT_LIST = f"药不进图：{EXCLUDE}：短词表"
GATE_EXCLUDE_OF = {"只是剂量": f"药不进图：{EXCLUDE}：纯剂量或给药方式", "给药计划": f"药不进图：{EXCLUDE}：纯剂量或给药方式",
                   "组别": f"药不进图：{EXCLUDE}：组别或阶段标签", "药类名": f"药不进图：{EXCLUDE}：药类泛称",
                   "对照、标准治疗": f"药不进图：{EXCLUDE}：对照或方案"}
GATE_DEFER_CODE = f"药不进图：{DEFER}：待核（名字里可能带研发编号、成分缩写或具体成分）"
GATE_DEFER_MODEL = f"药不进图：{DEFER}：待核（模型判的，没落进明确排除）"
GATE_DEFER_RULE_MERGE = f"药不进图：{DEFER}：待核（模型判不是药名，认药只靠规则归并）"
GATE_DEFER_OTHER = f"药不进图：{DEFER}：待核（判的理由不在明确排除那几类里）"
GATE_WHOLE_SENTENCE = f"药不进图：{NOT_ONE}：整句含具体药名（比较或联合用药，阶段 2 按原件拆）"
GATE_MERGED_NOT_DRUG = "药不进图：并到的对象被判不是药名"
GATE_MERGED_CANDIDATE = f"药不进图：{DEFER}：并到的对象还是候选"
GATE_NOT_LINKED = "药不进图：认药没生效（新药、候选或没有认药说法）"
SALT_WORDS = {"propionate", "hydrochloride", "acetate", "sulfate", "sulphate", "maleate", "mesylate", "mesilate", "tartrate", "citrate",
              "phosphate", "succinate", "fumarate", "besylate", "bromide", "chloride", "sodium", "potassium", "calcium", "dipropionate",
              "valerate", "butyrate", "hydrobromide", "tosylate", "lactate", "gluconate"}
ABBREV_INGREDIENT = re.compile(r"(?<![a-z0-9])[a-z]\.\s*[a-z]{4,}")   # C. propionate 这类：首字母缩写加成分
LONG_NUMBER = re.compile(r"(?<![\d.])\d{4,}(?![\d.])")                 # 52364 这类：四位以上的编号
COMBO = re.compile(r"(?<![a-z])(combined with|in combination|combination|compared (?:to|with)|versus|vs|plus|followed by|with|and)(?![a-z])|[+/&]")
INN_LIKE = re.compile(r"[a-z]{4,}(?:mab|mig|cept|tinib|ciclib|parib|lisib|stat|glutide|tide|vir|prazole|azole|olol|pril|sartan|floxacin|mycin|"
                      r"cillin|cycline|afil|gliptin|gliflozin|dronate|platin|taxel|rubicin|lukast|setron|dipine|terol|olone|semide|tidine|"
                      r"azepam|oxetine|triptan|plase|leukin|trexate|tecan|mustine|limus|degib|fungin|parin|xaban|gatran)")  # 国际通用名的常见词尾
CAPS_STOP = {"ARM", "PART", "DOSE", "GROUP", "COHORT", "CYCLE", "LEVEL", "STEP", "STAGE", "OR", "AND", "VS", "NA", "SOC", "USP", "BP", "BID", "TID",
             "QID", "QD", "QOD", "PRN", "IV", "IM", "SC", "SQ", "PO", "ML", "MG", "MCG", "IU", "KG", "TEST"}
LEXICON_STOP = {"water", "saline", "oxygen", "placebo", "vehicle", "control", "standard", "treatment", "therapy", "tablet", "tablets",
                "injection", "capsule", "capsules", "solution", "vitamin", "alcohol"}


def is_not_drug_name(claim) -> bool:
    """最新一条 drug.name_check 判"不是药名"（不管谁判的，照 atlas 现有口径 inventory._drugs_excluded）。"""
    return ((claim or {}).get("value") or {}).get("verdict") == "not_drug_name"


def identity_effective(claim) -> bool:
    """认药生效：最新一条 drug.identity 是 matched，锚点是骨架药或另一个药对象（自动连、按规则并、人核都是这样）。"""
    value = (claim or {}).get("value") or {}
    return value.get("status") == "matched" and (value.get("anchor") or {}).get("type") in ("skeleton", "object")


def model_only_conflict_passes(claim, ident) -> bool:
    """那 9 个冲突的去向：只有模型判"不是药名"、认药生效、而且认药不是只靠规则归并（step≠merge_rule：硬编号、官方对应、人核）→ 照常进图。"""
    return (is_not_drug_name(claim) and (claim or {}).get("method") == "model" and identity_effective(ident)
            and ((ident or {}).get("value") or {}).get("step") != "merge_rule")


def blocks_graph(claim, ident=None) -> bool:
    """建图挡板：最新一条判"不是药名"，除了 model_only_conflict_passes 那种。"""
    return is_not_drug_name(claim) and not model_only_conflict_passes(claim, ident)


def drug_names_in(name: str, lexicon) -> set[str]:
    """名字里出现的具体药名（底图药的名字、同义词、商品名，规范化后五个字以上；一到三个词连着比）。粗分用，不拆。"""
    from core_engine.objects import normalize_name

    words = normalize_name(name).split()
    grams = {" ".join(words[i:i + k]) for k in (1, 2, 3) for i in range(len(words) - k + 1)}
    return {g for g in grams if len(g) >= 5 and g in lexicon and g not in LEXICON_STOP}


def caps_abbrevs(name: str) -> set[str]:
    """原名里 2–5 个大写字母的独立缩写（不算后面紧跟连字符或数字的靶点写法 PD-1、BCL-2，也不算单位、给药方式、组别这类词）。"""
    from disambiguation import name_gate

    stop = CAPS_STOP | {w.upper() for w in name_gate.load_gate()["_stop"]}
    return {t for t in re.findall(r"(?<![A-Za-z0-9])[A-Z]{2,5}(?![A-Za-z0-9\-])", name or "") if t not in stop}


def not_drug_kind(name: str, claim, ident=None, lexicon=frozenset()) -> str:
    """一个"不是药名"的药对象归哪一类（返回不进图的原因）。顺序：测试对象、短词表 → 认药只靠规则归并的 → 整句含具体药名 →
    可能带研发编号或成分缩写 → 名字门的五种明确排除（模型判的也按同一套名字规则看）→ 其余待核。"""
    from disambiguation import name_gate

    value = (claim or {}).get("value") or {}
    by = value.get("by")
    if by == "m69-acceptance":
        return GATE_TEST
    if by == "short_list":
        return GATE_SHORT_LIST
    is_model = (claim or {}).get("method") == "model"
    if is_model and identity_effective(ident):
        return GATE_DEFER_RULE_MERGE  # 走到这里的认药生效者只剩规则归并的（其余照常进图，不来这里）
    s = (name or "").lower()
    hits = drug_names_in(name, lexicon) | {w for w in re.findall(r"[a-z]+", s) if INN_LIKE.fullmatch(w)}
    if hits and (len(hits) >= 2 or COMBO.search(s)):
        return GATE_WHOLE_SENTENCE
    if name_gate.CODE_LIKE.search(s) or LONG_NUMBER.search(s) or ABBREV_INGREDIENT.search(s) or set(re.findall(r"[a-z]+", s)) & SALT_WORDS or hits:
        return GATE_DEFER_CODE
    why = value.get("reason") if by == "name_gate" else name_gate.garbage_reason(name, "own")
    # 组别、对照、剂量这几类里夹着大写缩写的（Group 1 HCQ、Group C:TDF）：可能是具体成分的缩写，待核；药类那类里的大写多是靶点（KRAS、SGLT2），不算
    if (why or "").startswith(("组别", "对照、标准治疗", "只是剂量", "给药计划")) and caps_abbrevs(name):
        return GATE_DEFER_CODE
    for prefix, gate in GATE_EXCLUDE_OF.items():
        if (why or "").startswith(prefix):
            return gate
    return GATE_DEFER_MODEL if is_model else GATE_DEFER_OTHER


def drug_gate(oid: str, identity: dict, name_check: dict, not_drug: set, skel_drugs: set, name: str = "",
              lexicon=frozenset()) -> tuple[str | None, str]:
    """一个药对象进不进图：返回 (图里的药点 key, "")，或 (None, 不进的原因)。
    进图要两样：最新一条认药生效；本身和一路并到的对象都没被挡板（not_drug，见 blocks_graph）挡住。
    并到的那个对象自己还是候选（认药 status=human）的，暂缓。"""
    if oid in not_drug:
        return None, not_drug_kind(name, name_check.get(oid), identity.get(oid), lexicon)
    if not identity_effective(identity.get(oid)):
        return None, GATE_NOT_LINKED
    key = resolve_identity(oid, identity, skel_drugs, not_drug=not_drug)
    if not key:
        return None, GATE_MERGED_NOT_DRUG
    if key != oid and key not in skel_drugs and ((identity.get(key) or {}).get("value") or {}).get("status") == "human":
        return None, GATE_MERGED_CANDIDATE
    return key, ""


def gate_summary(gate_out: dict, drug_key: dict) -> dict:
    """药门的账：进图的药对象数；不进图的按大类（明确排除、暂缓进图、不建成一个药、其余）和细类各多少。"""
    big = Counter()
    for why in gate_out.values():
        part = why.removeprefix("药不进图：").split("：")[0]
        big[part if part in (EXCLUDE, DEFER, NOT_ONE) else "其余（认药没生效、并到的对象被挡）"] += 1
    return {"进图的药对象": len(drug_key), "不进图": dict(big), "细类": dict(Counter(gate_out.values()))}


def tests_ends(drug_ids, drug_key: dict, gate_out: dict) -> tuple[list[str], Counter]:
    """一个试验的测试药对象 → TESTS 线的终点（去重：两个药对象并到同一个骨架药只画一条）和按规则不画的计数。
    没有这个药对象的照原样交给出处门（记 endpoint_missing）。"""
    ends, why = set(), Counter()
    for d in drug_ids:
        if d in drug_key:
            ends.add(drug_key[d])
        elif d in gate_out:
            why["TESTS 不画：" + gate_out[d].removeprefix("药不进图：")] += 1
        else:
            ends.add(d)
    return sorted(ends), why


# 每条线的来路，五档（设计《10》第五节；靠前的优先）。说法表的来路（method）和骨架线的 public_db 对过来。
TIER_REVIEWED, TIER_LICENSED, TIER_OFFICIAL, TIER_PUBLIC_DB, TIER_CANDIDATE = "人核过", "授权数据", "官方栏目原样", "公开库收录", "模型或规则判定"
TIER_OF_SOURCE = {"reviewed": TIER_REVIEWED, "licensed": TIER_LICENSED, "registry": TIER_OFFICIAL, "public_db": TIER_PUBLIC_DB,
                  "model": TIER_CANDIDATE}


def tier_of(source_kind: str, line_kind: str = "fact") -> str:
    """线的来路档。结构线（同名对：我们按名字配的）没有说法来路，记"模型或规则判定"——它不是事实，只用来把同一个药的两个骨架节点并起来；
    认不出的来路也算这一档（宁缺）。"""
    if line_kind != "fact":
        return TIER_CANDIDATE
    return TIER_OF_SOURCE.get(source_kind or "", TIER_CANDIDATE)


# ── CSV 写手 ──────────────────────────────────────────────────────────
class Out:
    """点文件、线文件的写手：同时记数。线进文件之前过出处门。"""

    def __init__(self, csv_dir: Path):
        self.dir = csv_dir
        self.files, self.writers = {}, {}
        self.nodes = Counter()   # 标签 → 点数
        self.rels = Counter()    # 线类型 → 线数
        self.skipped = defaultdict(Counter)   # 线类型 → 原因 → 条数（没建）
        self.by_rule = Counter()              # 按规则不画
        self.date_missing = Counter()         # 线类型 → 缺日期的条数
        self.keys = defaultdict(set)          # 标签 → key 集合（线两头存在不存在）
        self.specs = {}                       # 文件名 → ("node"/"rel", 列名)
        self.tiers = defaultdict(Counter)     # 线类型 → 来路五档 → 条数

    def _open(self, fname: str, header: list[str], cols: list[str], kind: str, extra=None):
        f = open(self.dir / fname, "w", encoding="utf-8", newline="")
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        self.files[fname], self.writers[fname] = f, w
        self.specs[fname] = {"kind": kind, "cols": cols, **(extra or {})}

    def node_file(self, fname: str, label: str, cols: list[str], labels: str | None = None):
        self._open(fname, ["key:ID", *cols, ":LABEL"], [c.split(":")[0] for c in cols], "node", {"label": label, "labels": labels or label,
                                                                                                    "rows": 0})

    def rel_file(self, fname: str, rtype: str, cols: list[str]):
        self._open(fname, [":START_ID", ":END_ID", "source_kind", "tier", "ref", "date", "line_kind", *cols],
                   [c.split(":")[0] for c in cols], "rel", {"type": rtype, "rows": 0})

    def node(self, fname: str, label: str, key: str, **props):
        spec = self.specs[fname]
        self.writers[fname].writerow([key, *[props.get(c, "") for c in spec["cols"]], spec["labels"]])
        spec["rows"] += 1
        self.nodes[label] += 1
        self.keys[label].add(key)

    def rel(self, fname: str, start: str, end: str, source_kind: str, ref: str, date_: str, line_kind: str = "fact",
            start_label: str = "", end_label: str = "", **props) -> bool:
        """出处门：事实线要有来路和出处，结构线要有出处；两头的点要存在。过不了的不写，按线类型和原因计数。"""
        spec = self.specs[fname]
        rtype = spec["type"]
        if not ref:
            self.skipped[rtype]["no_ref"] += 1
            return False
        if line_kind == "fact" and not source_kind:
            self.skipped[rtype]["no_source_kind"] += 1
            return False
        tier = tier_of(source_kind, line_kind)
        if line_kind == "fact" and tier == TIER_CANDIDATE:  # 模型或规则判定的事实线只是候选，第一次建图不进
            self.by_rule[f"{rtype} 不画：来路是{TIER_CANDIDATE}（只是候选）"] += 1
            return False
        if start_label and start not in self.keys[start_label] or end_label and end not in self.keys[end_label]:
            self.skipped[rtype]["endpoint_missing"] += 1
            return False
        self.writers[fname].writerow([start, end, source_kind, tier, ref, date_, line_kind, *[props.get(c, "") for c in spec["cols"]]])
        spec["rows"] += 1
        self.rels[rtype] += 1
        self.tiers[rtype][tier] += 1
        if line_kind == "fact" and not date_:
            self.date_missing[rtype] += 1
        return True

    def close(self):
        for f in self.files.values():
            f.close()


NODE_SPECS = {  # 文件名 → (标签, 列)
    "node_gene.csv": ("Gene", ["name", "symbol", "id_scheme", "origin"]),
    "node_pathway.csv": ("Pathway", ["name", "id_scheme", "origin"]),
    "node_disease.csv": ("Disease", ["name", "id_scheme", "eligible_for_indication:boolean", "origin"]),
    "node_drug_skeleton.csv": ("Drug", ["name", "id_scheme", "node_type", "origin", "object_ids:string[]"]),
    "node_drug_outside.csv": ("Drug", ["name", "id_scheme", "origin"]),
    "node_trial.csv": ("Trial", ["nct", "name", "phases:string[]", "max_phase", "status", "first_posted", "sponsor_class",
                                 "condition_ancestors:string[]", "in_census:boolean"]),
    "node_org.csv": ("Org", ["name", "country", "country_method"]),
    "node_condition.csv": ("Condition", ["name", "id_scheme", "id_value"]),
    "node_application.csv": ("Application", ["name"]),
}
_FACT = ["basis"]
REL_SPECS = {  # 文件名 → (线类型, 额外列)
    "rel_TESTS.csv": ("TESTS", []),
    "rel_STUDIES.csv": ("STUDIES", []),
    "rel_SPONSORED_BY.csv": ("SPONSORED_BY", []),
    "rel_TARGETS.csv": ("TARGETS", ["relation", "source_dbs:string[]", "source_urls:string[]", "mechanism", "conflict:boolean",
                                    "payload", "multi_target:boolean", "source_name"]),
    "rel_IN_PATHWAY.csv": ("IN_PATHWAY", ["source_dbs:string[]", "source_urls:string[]"]),
    "rel_INDICATED_FOR.csv": ("INDICATED_FOR", ["relation", "source_dbs:string[]", "source_urls:string[]", "mechanism"]),
    "rel_SUBTYPE_OF.csv": ("SUBTYPE_OF", ["source_dbs:string[]"]),
    "rel_SAME_DRUG_IN_SKELETON.csv": ("SAME_DRUG_IN_SKELETON", ["basis"]),
    "rel_SAME_AS.csv": ("SAME_AS", []),
}
NODE_FILE_OF = {"gene": "node_gene.csv", "pathway": "node_pathway.csv", "disease": "node_disease.csv"}


def new_out(csv_dir: Path) -> Out:
    out = Out(csv_dir)
    for fname, (label, cols) in NODE_SPECS.items():
        out.node_file(fname, label, cols)
    for fname, (rtype, cols) in REL_SPECS.items():
        out.rel_file(fname, rtype, cols)
    return out


# ── 读库 ──────────────────────────────────────────────────────────────
def stream(conn, sql: str, params: dict | None = None, size: int = CHUNK):
    """服务器端游标分批读（同一个只读事务里）。"""
    from sqlalchemy import text

    result = conn.execution_options(stream_results=True, max_row_buffer=size).execute(text(sql), params or {})
    yield from result.mappings()


def merge_by_subject(objects, claims):
    """两条都按 object_id / subject_id 排好序的流合并：每个对象配上它的一组说法（谓词 → 行）。没有说法的对象配空。"""
    claims = itertools.groupby(claims, key=lambda r: r["subject_id"])
    cur = next(claims, None)
    for obj in objects:
        oid = obj["object_id"]
        while cur is not None and cur[0] < oid:  # 说法指向的对象不在这一类里（不该有）：丢掉
            cur = next(claims, None)
        if cur is not None and cur[0] == oid:
            yield obj, {r["predicate"]: r for r in cur[1]}
            cur = next(claims, None)
        else:
            yield obj, {}


def table_exists(conn, name: str) -> bool:
    from sqlalchemy import text

    return conn.execute(text("SELECT to_regclass(:n) IS NOT NULL"), {"n": name}).scalar()


def predicate_exists(conn, pattern: str) -> bool:
    from sqlalchemy import text

    return bool(conn.execute(text("SELECT 1 FROM atlas_claims WHERE predicate LIKE :p LIMIT 1"), {"p": pattern}).first())


# ── 导出 ──────────────────────────────────────────────────────────────
def pick_sample(ids, n: int | None, seed: int = 0) -> set | None:
    """小批：按种子随机取 n 个（不是前 n 个；同一批编号、同一种子每次取到同样的）。n 为空是整份（返回 None）。"""
    if not n:
        return None
    ids = sorted(ids)
    return set(random.Random(seed).sample(ids, min(n, len(ids))))


def export_csv(conn, version_id: int, csv_dir: Path, rules: dict, sample: int | None = None, seed: int = 0) -> dict:
    """在一个只读事务里把骨架表和说法表导成 CSV。返回 {out, checks, source_mark, not_connected}。
    sample=N：小批，只导按 seed 随机取的 N 个试验和它们的线（测试药、适应症、申办方）；骨架、药点、机构等照整份导。"""
    from sqlalchemy import text

    one = lambda sql, **kw: conn.execute(text(sql), kw).scalar()  # noqa: E731
    ver = conn.execute(text("SELECT name, version, license, dataset_doi, source_dir, manifest FROM atlas_skeleton_versions WHERE version_id=:v"),
                       {"v": version_id}).one()
    label = f"{ver.name} {ver.version}"
    sdate = rules["skeleton_dates"].get(label, "")
    order = rules["phase_order"]
    out = new_out(csv_dir)
    source_mark = {"max_claim_id": one("SELECT coalesce(max(claim_id), 0) FROM atlas_claims"), "skeleton": label,
                   "objects": dict(conn.execute(text("SELECT kind, count(*) FROM atlas_objects GROUP BY 1")).all()),
                   "census_pull_id": one("SELECT max(pull_id) FROM atlas_census_pulls WHERE ok") if table_exists(conn, "atlas_census_pulls") else None}
    keep = pick_sample([r[0] for r in conn.execute(text("SELECT object_id FROM atlas_objects WHERE kind='trial'"))], sample, seed) if sample else None
    if keep is not None:
        source_mark["sample"] = {"trials": len(keep), "seed": seed}

    # 一、非试验的对象、药的身份说法、机构国家、药的靶点说法（量小，放内存）
    skel_drugs = {r[0] for r in conn.execute(text("SELECT node_id FROM atlas_skel_nodes WHERE version_id=:v AND kind='drug'"), {"v": version_id})}
    objs = {r["object_id"]: r for r in stream(conn, "SELECT object_id, kind, id_scheme, id_value, name FROM atlas_objects "
                                                      "WHERE kind <> 'trial' ORDER BY object_id COLLATE \"C\"")}
    preds = ["org.country", rules["drug_identity_predicate"], NAME_CHECK_PREDICATE, *rules["drug_target_predicates"]]
    identity, country, targets, name_check = {}, {}, defaultdict(list), {}
    for r in stream(conn, "SELECT DISTINCT ON (subject_id, predicate) claim_id, subject_id, predicate, value, method, source_date, event_date "
                          "FROM atlas_claims WHERE predicate = ANY(:p) ORDER BY subject_id, predicate, claim_id DESC", {"p": preds}):
        if r["predicate"] == "org.country":
            country[r["subject_id"]] = r
        elif r["predicate"] == rules["drug_identity_predicate"]:
            identity[r["subject_id"]] = r
        elif r["predicate"] == NAME_CHECK_PREDICATE:
            name_check[r["subject_id"]] = r
        else:
            targets[r["subject_id"]].append(r)
    not_drug = {s for s, r in name_check.items() if blocks_graph(r, identity.get(s))}
    lexicon = {r[0] for r in conn.execute(text(  # 底图药的名字、同义词、商品名：只用来粗分"整句里夹着具体药名"
        "SELECT DISTINCT a.alias_norm FROM atlas_skel_aliases a JOIN atlas_skel_nodes n ON n.version_id = a.version_id AND n.node_id = a.node_id "
        "WHERE a.version_id = :v AND n.kind = 'drug' AND a.alias_kind IN ('name', 'synonym', 'trade_name') AND length(a.alias_norm) >= 5"),
        {"v": version_id})} if not_drug else set()
    drug_key, gate_out = {}, {}  # 进图的药对象 → 药点 key；不进图的 → 原因
    for oid, o in objs.items():
        if o["kind"] == "drug":
            key, why = drug_gate(oid, identity, name_check, not_drug, skel_drugs, name=o["name"], lexicon=lexicon)
            if key:
                drug_key[oid] = key
            else:
                gate_out[oid] = why
    out.by_rule.update(Counter(gate_out.values()))
    source_mark["drug_gate"] = gate_summary(gate_out, drug_key)  # 建图记录里分开报：明确排除、暂缓进图、不建成一个药
    outside_keys = {k for k in drug_key.values() if k not in skel_drugs}  # 骨架外的药点：骨架节点不在这一版的、按规则并到的那个对象
    absorbed = defaultdict(list)  # 骨架药 → 并进它的药对象
    for oid, k in drug_key.items():
        if k != oid:
            absorbed[k].append(oid)

    # 二、骨架点
    for kind in ("gene", "pathway", "disease", "drug"):
        fname = NODE_FILE_OF.get(kind, "node_drug_skeleton.csv")
        label_ = NODE_SPECS[fname][0]
        for r in stream(conn, "SELECT node_id, name, symbol, id_scheme, node_type, eligible_for_indication FROM atlas_skel_nodes "
                              "WHERE version_id=:v AND kind=:k ORDER BY node_id COLLATE \"C\"", {"v": version_id, "k": kind}):
            props = {"name": _s(r["name"]), "id_scheme": r["id_scheme"], "origin": "skeleton"}
            if kind == "gene":
                props["symbol"] = _s(r["symbol"])
            elif kind == "disease":
                props["eligible_for_indication"] = "true" if r["eligible_for_indication"] else "false"
            elif kind == "drug":
                props.update(node_type=_s(r["node_type"]), object_ids=_arr(sorted(absorbed.get(r["node_id"], []))))
            out.node(fname, label_, r["node_id"], **props)
    mesh_to_disease = defaultdict(list)
    gene_symbol = {r["node_id"]: r["symbol"] or "" for r in stream(conn, "SELECT node_id, symbol FROM atlas_skel_nodes WHERE version_id=:v AND kind='gene'", {"v": version_id})}
    drug_info = {r["node_id"]: (r["node_type"] or "", (r["name"] or "").strip().lower()) for r in stream(
        conn, "SELECT node_id, node_type, name FROM atlas_skel_nodes WHERE version_id=:v AND kind='drug'", {"v": version_id})}
    partner = {}  # 同名对的另一个节点：DrugBank 节点没有药的类型，借用 ChEMBL 那个节点的
    for r in stream(conn, "SELECT chembl_node_id AS a, drugbank_node_id AS b FROM atlas_skel_same_drug WHERE version_id=:v AND status='paired'", {"v": version_id}):
        partner[r["a"]], partner[r["b"]] = r["b"], r["a"]
    nt = rules["not_target"]

    def drug_types(node_id):
        t, name = drug_info.get(node_id, ("", ""))
        pt, pname = drug_info.get(partner.get(node_id), ("", ""))
        return {x for x in (t, pt) if x}, name or pname

    def is_adc(node_id):
        return bool(drug_types(node_id)[0] & set(nt["adc_types"]))

    def is_antibody(node_id):
        types, name = drug_types(node_id)
        return bool(types & set(nt["antibody_types"])) or (name.endswith(nt["antibody_name_suffix"]) and " " not in name.strip())

    payload_genes = set()  # ADC 的载荷机制指向过的基因
    for r in stream(conn, "SELECT src_id, dst_id, mechanisms FROM atlas_skel_edges WHERE version_id=:v AND edge_kind='drug_gene' AND is_target", {"v": version_id}):
        if is_adc(r["src_id"]) and is_payload_edge(r["mechanisms"], False, rules):
            payload_genes.add(r["dst_id"])
    for r in stream(conn, "SELECT node_id, xrefs FROM atlas_skel_nodes WHERE version_id=:v AND kind='disease' AND eligible_for_indication "
                          "ORDER BY node_id COLLATE \"C\"", {"v": version_id}):
        for m in mesh_ids_of(r["xrefs"]):
            mesh_to_disease[m].append(r["node_id"])

    # 三、骨架线（事实线：来路 public_db，出处是骨架记录号，日期是骨架发布日）
    skel_ref = lambda no: f"skel:{version_id}:{no}"  # noqa: E731
    back_ref = None
    for r in stream(conn, "SELECT edge_no, edge_kind, src_id, dst_id, relation, is_target, source_dbs, source_urls, mechanisms, conflict "
                          "FROM atlas_skel_edges WHERE version_id=:v AND NOT explore_only ORDER BY edge_no", {"v": version_id}):
        kind, src, dst, no = r["edge_kind"], r["src_id"], r["dst_id"], r["edge_no"]
        urls = [u for u in r["source_urls"] or [] if isinstance(u, str)]
        if kind == "drug_gene":
            if not r["is_target"]:
                out.by_rule["drug_gene非靶点关系(酶/转运体/载体)"] += 1
                continue
            if is_adc(src) and is_payload_edge(r["mechanisms"], dst in payload_genes, rules):
                out.by_rule["drug_gene不算靶点：ADC 的载荷"] += 1
                continue
            if is_antibody(src) and is_fc_effector(r["source_dbs"], gene_symbol.get(dst, ""), rules):
                out.by_rule["drug_gene不算靶点：抗体的 Fc 受体/补体（只来自 DrugBank）"] += 1
                continue
            wrote = out.rel("rel_TARGETS.csv", src, dst, "public_db", skel_ref(no), sdate, start_label="Drug", end_label="Gene",
                            relation=r["relation"], source_dbs=_arr(r["source_dbs"]), source_urls=_arr(urls),
                            mechanism=_arr(r["mechanisms"] or []), conflict="" if r["conflict"] is None else str(bool(r["conflict"])).lower(),
                            source_name=label)
            if wrote and back_ref is None:  # 验收用：一条点得回"底图哪一版的哪条线"的线（写出的第一条骨架靶点线）
                back_ref = skeleton_back_ref(label, version_id, "drug_gene", no, src, dst, r["relation"], r["source_dbs"])
        elif kind == "pathway_gene":
            a, b = (src, dst) if src in out.keys["Gene"] else (dst, src)  # 方向按点的种类定：基因指向通路
            out.rel("rel_IN_PATHWAY.csv", a, b, "public_db", skel_ref(no), sdate, start_label="Gene", end_label="Pathway",
                    source_dbs=_arr(r["source_dbs"]), source_urls=_arr(urls))
        elif kind == "disease_disease":  # from 是上级、to 是下级；图里画成下级指向上级
            out.rel("rel_SUBTYPE_OF.csv", dst, src, "public_db", skel_ref(no), sdate, start_label="Disease", end_label="Disease",
                    source_dbs=_arr(r["source_dbs"]))
        elif kind == "drug_disease":
            if r["relation"] != "INDICATION":
                out.by_rule[f"drug_disease只画适应症，不画{r['relation']}"] += 1
                continue
            out.rel("rel_INDICATED_FOR.csv", src, dst, "public_db", skel_ref(no), sdate, start_label="Drug", end_label="Disease",
                    relation=r["relation"], source_dbs=_arr(r["source_dbs"]), source_urls=_arr(urls), mechanism=_arr(r["mechanisms"] or []))
    skel_targets_written = out.rels["TARGETS"]  # 骨架自己的靶点线到这里为止；后面还有说法来的
    for r in stream(conn, "SELECT chembl_node_id, drugbank_node_id, status FROM atlas_skel_same_drug WHERE version_id=:v "
                          "ORDER BY chembl_node_id, drugbank_node_id", {"v": version_id}):
        if r["status"] != "paired":
            out.by_rule[f"同名对不画({r['status']})"] += 1
            continue
        out.rel("rel_SAME_DRUG_IN_SKELETON.csv", r["chembl_node_id"], r["drugbank_node_id"], "", f"atlas_skel_same_drug:{version_id}:"
                f"{r['chembl_node_id']}|{r['drugbank_node_id']}", sdate, line_kind="structure", start_label="Drug", end_label="Drug",
                basis="name_match")

    # 四、对象册的点：机构、适应症、骨架外的药、注册申请（M52 认到骨架药的药对象不另建点；过不了药门的不建点）
    for oid, o in sorted(objs.items()):
        kind = o["kind"]
        if kind == "org":
            c = country.get(oid)
            out.node("node_org.csv", "Org", oid, name=_s(o["name"]), country=_s(((c or {}).get("value") or {}).get("country")),
                     country_method=_s((c or {}).get("method")))
        elif kind == "condition":
            out.node("node_condition.csv", "Condition", oid, name=_s(o["name"]), id_scheme=o["id_scheme"], id_value=_s(o["id_value"]))
        elif kind == "drug" and oid in outside_keys:
            out.node("node_drug_outside.csv", "Drug", oid, name=_s(o["name"]), id_scheme=o["id_scheme"], origin="outside")
        elif kind == "application":
            out.node("node_application.csv", "Application", oid, name=_s(o["name"]))
    # 适应症 → 骨架疾病（MeSH 号对交叉编号）
    for oid, o in sorted(objs.items()):
        if o["kind"] == "condition" and o["id_scheme"] == "mesh":
            for d in sorted(mesh_to_disease.get(o["id_value"], [])):
                out.rel("rel_SAME_AS.csv", oid, d, "public_db", f"skel:{version_id}:{d}#MESH:{o['id_value']}", sdate,
                        start_label="Condition", end_label="Disease")
    # 骨架外药（和并进骨架药的药）的靶点说法：每个来路各画一条；骨架自己的靶点边上面已经画了，所以 drug.target.skeleton 不读
    seen = set()
    for oid in sorted(targets):
        if oid not in drug_key:
            continue
        start = drug_key[oid]
        if start not in out.keys["Drug"]:
            out.skipped["TARGETS"]["endpoint_missing"] += 1
            continue
        for r in sorted(targets[oid], key=lambda x: x["predicate"]):
            for t in (r["value"] or {}).get("targets") or []:
                gene = t.get("gene_node")
                if (start, gene, r["predicate"]) in seen:
                    continue
                seen.add((start, gene, r["predicate"]))
                src = t.get("source") or {}
                out.rel("rel_TARGETS.csv", start, gene or "", r["method"], f"claim:{r['claim_id']}", claim_date(r),
                        start_label="Drug", end_label="Gene", relation=_s(t.get("action")), source_dbs=_arr(src.get("source_dbs")),
                        source_urls=_arr(src.get("urls")), mechanism=_s(src.get("mechanism")),
                        conflict="" if (r["value"] or {}).get("conflict_flag") is None else str(bool(r["value"]["conflict_flag"])).lower(),
                        payload=_s(t.get("payload")), multi_target="true" if t.get("multi_target") else "",
                        source_name=_s(src.get("name") or src.get("kind") or r["predicate"]))

    # 五、试验：对象册的试验和它们的当前说法，两条排好序的流合并
    in_census = None
    if table_exists(conn, "atlas_global_trials"):
        in_census = {r[0] for r in conn.execute(text("SELECT nct FROM atlas_global_trials WHERE in_census"))}
    claim_stream = stream(conn, "SELECT DISTINCT ON (subject_id COLLATE \"C\", predicate) claim_id, subject_id, predicate, value, method, source_date, "
                                "event_date FROM atlas_claims WHERE predicate = ANY(:p) "
                                "AND subject_id IN (SELECT object_id FROM atlas_objects WHERE kind='trial') "
                                "ORDER BY subject_id COLLATE \"C\", predicate, claim_id DESC", {"p": rules["trial_predicates"]})
    trial_stream = stream(conn, "SELECT object_id, id_value, name FROM atlas_objects WHERE kind='trial' ORDER BY object_id COLLATE \"C\"")
    for obj, cl in merge_by_subject(trial_stream, claim_stream):
        oid = obj["object_id"]
        if keep is not None and oid not in keep:  # 小批：没抽到的试验连同它的线都不导
            continue
        val = lambda p, default=None: (cl[p]["value"] if p in cl else default)  # noqa: E731
        phases = val("trial.phase") or []
        anc = [a.get("id") for a in val("trial.condition_ancestors") or [] if isinstance(a, dict) and a.get("id")]
        out.node("node_trial.csv", "Trial", oid, nct=obj["id_value"], name=_s(obj["name"]), phases=_arr(phases),
                 max_phase=max_phase(phases, order), status=_s(val("trial.status")), first_posted=_s(val("trial.first_posted")),
                 sponsor_class=_s((val("trial.sponsor_class") or {}).get("class") if isinstance(val("trial.sponsor_class"), dict) else ""),
                 condition_ancestors=_arr(anc),
                 in_census="" if in_census is None else ("true" if obj["id_value"] in in_census else "false"))
        for pred, fname, items_of, end_label in (
                ("trial.test_drugs", "rel_TESTS.csv", lambda v: [d.get("object_id") for d in (v or {}).get("drugs") or []], "Drug"),
                ("trial.conditions", "rel_STUDIES.csv", lambda v: [c.get("object_id") for c in v or []], "Condition"),
                ("trial.sponsor", "rel_SPONSORED_BY.csv", lambda v: [(v or {}).get("object_id")], "Org")):
            if pred not in cl:
                continue
            r = cl[pred]
            ends = sorted({i for i in items_of(r["value"]) if i})
            if end_label == "Drug":  # 药对象换成药点（并到同一骨架药的只留一条），过不了药门的不画
                ends, why = tests_ends(ends, drug_key, gate_out)
                out.by_rule.update(why)
            for end in ends:
                out.rel(fname, oid, end, r["method"], f"claim:{r['claim_id']}", claim_date(r), start_label="Trial", end_label=end_label)
    out.close()

    # 六、自检：另用 SQL 数一遍源头，和刚写出的数逐类对
    n_obj = {k: v for k, v in source_mark["objects"].items()}
    mapped = sum(1 for oid, k in drug_key.items() if k != oid)
    skel_n = dict(conn.execute(text("SELECT kind, count(*) FROM atlas_skel_nodes WHERE version_id=:v GROUP BY 1"), {"v": version_id}).all())
    a1 = {"trial": [out.nodes["Trial"], n_obj.get("trial", 0) if keep is None else len(keep)],
          "drug": [out.nodes["Drug"], skel_n.get("drug", 0) + a1_outside_drugs(conn, version_id, rules)],
          "gene": [out.nodes["Gene"], skel_n.get("gene", 0)]}
    a1 = {k: {"graph": v[0], "source": v[1], "diff": v[0] - v[1]} for k, v in a1.items()}
    sk = {r[0]: r[1] for r in conn.execute(text(
        "SELECT edge_kind || CASE WHEN edge_kind='drug_gene' AND is_target THEN '+t' ELSE '' END, count(*) FROM atlas_skel_edges "
        "WHERE version_id=:v AND NOT explore_only GROUP BY 1"), {"v": version_id})}
    rel_check = {}
    for rtype, src_key in (("TARGETS", "drug_gene+t"), ("IN_PATHWAY", "pathway_gene"), ("SUBTYPE_OF", "disease_disease")):
        extra = out.skipped.get(rtype, {}).get("endpoint_missing", 0) if rtype != "TARGETS" else 0  # TARGETS 里还混着说法来的线，单算
        rel_check[rtype] = {"skeleton_written_or_skipped": sk.get(src_key, 0),
                            "graph": skel_targets_written if rtype == "TARGETS" else out.rels[rtype], "skipped_endpoint": extra}
        if rtype == "TARGETS":  # 骨架靶点类边里按 M24 靶点小件裁定拿掉的：ADC 载荷、抗体的 Fc 受体/补体
            rel_check[rtype]["not_target_by_rule"] = sum(v for k, v in out.by_rule.items() if k.startswith("drug_gene不算靶点"))
    nc = []
    for p in rules["pending"]:
        nc.append({"name": p["name"], "owner": p["owner"], "waiting_for": p.get("note") or "该模块的数据还没进说法表"})
    for p in rules["predicate_needs"]:
        if not predicate_exists(conn, p["predicate"]):
            nc.append({"name": p["name"], "owner": p["owner"], "waiting_for": f"说法 {p['predicate']} 还没有"})
    if in_census is None:
        nc.append({"name": "试验在不在普查盘里（in_census）", "owner": "M53", "waiting_for": "表 atlas_global_trials 还没有"})
    record = skeleton_record(label, version_id, ver.dataset_doi, sdate, ver.manifest,
                             nodes={"药": out.specs["node_drug_skeleton.csv"]["rows"], "靶点基因": out.nodes["Gene"], "疾病": out.nodes["Disease"],
                                    "通路": out.nodes["Pathway"]},
                             lines={"药打哪个靶点": skel_targets_written, "靶点在哪条通路": out.rels["IN_PATHWAY"],
                                    "疾病的上下级": out.rels["SUBTYPE_OF"], "药批过哪些病": out.rels["INDICATED_FOR"]},
                             back_ref=back_ref)
    source_mark["skeleton_record"] = record
    return {"out": out, "a1": a1, "rel_check": rel_check, "source_mark": source_mark, "not_connected": nc, "label": label,
            "license": ver.license, "mapped_drugs": mapped, "skeleton_record": record}


def skeleton_back_ref(label: str, version_id: int, edge_kind: str, edge_no: int, src: str, dst: str, relation, source_dbs) -> dict:
    """一条骨架线点回底图：图里的出处 ref（skel:<版本号>:<导入序号>），加底图原文件和那一行的原始标识（from、to、relation）。"""
    return {"ref": f"skel:{version_id}:{edge_no}", "底图": label, "原始文件": f"{edge_kind}.parquet",
            "原始标识": {"from": src, "to": dst, "relation": relation}, "来源库": list(source_dbs or [])}


def skeleton_record(label: str, version_id: int, doi: str, release_date: str, manifest: dict | None, nodes: dict, lines: dict, back_ref) -> dict:
    """建图记录里多记的三样（设计《10》、06 第 4.5 节）：实际导入的底图版本（含发布日、数据集编号、文件校验值）、
    范围（底图四类点、四类线各多少）、一条点得回"底图哪一版的哪条线"的关系。写进 atlas_graph_builds.source_mark。"""
    files = (manifest or {}).get("files") or []
    return {"底图": label, "version_id": version_id, "发布日": release_date, "数据集": doi,
            "文件校验": {f.get("name"): f.get("md5") for f in files}, "校验都对": bool(files) and all(f.get("md5_ok") for f in files),
            "范围": {"四类点": nodes, "四类线": lines}, "点回底图的一条线": back_ref}


def a1_outside_drugs(conn, version_id: int, rules: dict) -> int:
    """A1 自检用：另用 SQL 数骨架外药点。认药生效、没被挡板挡住（见 blocks_graph）的药对象里，① 并到的那个对象
    （它自己没认上、不是候选、没被挡板挡住、是药对象；只数一跳）；② 锚点是骨架药、但这一版骨架里没有那个节点的（它自己是一个点）。"""
    from sqlalchemy import text

    return conn.execute(text(
        "WITH i AS (SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE predicate=:p ORDER BY subject_id, claim_id DESC), "
        "nd AS (SELECT subject_id FROM (SELECT DISTINCT ON (subject_id) subject_id, value, method FROM atlas_claims WHERE predicate=:n "
        "ORDER BY subject_id, claim_id DESC) x WHERE value->>'verdict' = 'not_drug_name' AND NOT (method = 'model' AND subject_id IN "
        "(SELECT subject_id FROM i WHERE value->>'status' = 'matched' AND value->'anchor'->>'type' IN ('skeleton', 'object') "
        "AND coalesce(value->>'step', '') <> 'merge_rule'))), "
        "ok AS (SELECT i.subject_id, i.value->'anchor' AS a FROM i JOIN atlas_objects o ON o.object_id = i.subject_id AND o.kind = 'drug' "
        "WHERE i.value->>'status' = 'matched' AND i.value->'anchor'->>'type' IN ('skeleton', 'object') AND i.subject_id NOT IN (SELECT subject_id FROM nd)) "
        "SELECT (SELECT count(DISTINCT a->>'object_id') FROM ok WHERE a->>'type' = 'object' AND a->>'object_id' NOT IN (SELECT subject_id FROM ok) "
        "AND a->>'object_id' NOT IN (SELECT subject_id FROM nd) AND a->>'object_id' IN (SELECT object_id FROM atlas_objects WHERE kind = 'drug') "
        "AND a->>'object_id' NOT IN (SELECT subject_id FROM i WHERE value->>'status' = 'human')) "
        "+ (SELECT count(*) FROM ok WHERE a->>'type' = 'skeleton' AND NOT EXISTS (SELECT 1 FROM atlas_skel_nodes s WHERE s.version_id = :v "
        "AND s.kind = 'drug' AND s.node_id IN (SELECT jsonb_array_elements_text(COALESCE(a->'node_ids', CAST('[]' AS jsonb))))))"),
        {"p": rules["drug_identity_predicate"], "n": NAME_CHECK_PREDICATE, "v": version_id}).scalar()


def write_manifest(out: Out, csv_dir: Path) -> dict:
    manifest = {name: {k: v for k, v in spec.items() if k in ("kind", "label", "type", "rows")} for name, spec in out.specs.items() if spec["rows"]}
    (csv_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    return manifest


# ── 离线导入 ──────────────────────────────────────────────────────────
def import_command(build_dir: Path, build_id: int, manifest: dict, rules: dict) -> list[str]:
    """docker run … neo4j-admin database import full。容器名、路径、镜像都是脚本自己拼的，不收用户输入。"""
    image = APP.GRAPH_IMAGE or rules["image"]
    cmd = ["docker", "run", "--rm", "--name", f"{APP.GRAPH_IMPORT_PREFIX}-{build_id}", "--user", f"{os.getuid()}:{os.getgid()}",
           "--memory", "3g", "--memory-swap", "3g", "-v", f"{build_dir / 'data'}:/data", "-v", f"{build_dir / 'logs'}:/logs",
           "-v", f"{build_dir / 'csv'}:/import:ro", image, "neo4j-admin", "database", "import", "full", "neo4j",
           "--multiline-fields=true", "--max-off-heap-memory=1g", "--report-file=/logs/import.report"]
    for fname, spec in sorted(manifest.items()):
        if spec["kind"] == "node":
            cmd.append(f"--nodes={spec['label']}=/import/{fname}")
        else:
            cmd.append(f"--relationships={spec['type']}=/import/{fname}")
    return cmd


def parse_import_output(text_: str) -> dict:
    """导入工具打印的"Imported: N nodes, M relationships"。解析不出返回空。"""
    nodes = re.search(r"([\d,]+)\s+nodes", text_)
    rels = re.search(r"([\d,]+)\s+relationships", text_)
    to_int = lambda m: int(m.group(1).replace(",", "")) if m else None  # noqa: E731
    return {"nodes": to_int(nodes), "relationships": to_int(rels)}


def run_import(cmd: list[str]) -> tuple[int, str]:
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


# ── build ─────────────────────────────────────────────────────────────
def pick_skeleton(conn, ref: str) -> int:
    from sqlalchemy import text

    rows = conn.execute(text("SELECT version_id, status FROM atlas_skeleton_versions WHERE (version = :r OR CAST(version_id AS text) = :r) "
                             "ORDER BY version_id DESC"), {"r": str(ref)}).all()
    if not rows:
        raise RuntimeError(f"没有这个骨架版本：{ref}")
    vid, status = rows[0]
    if status not in ("ready", "active", "previous"):
        raise RuntimeError(f"骨架版本 {vid} 的状态是 {status}，还没核对通过（要 ready、active 或 previous）")
    return vid


def build(engine, skeleton: str, rules: dict | None = None, root: Path | None = None, runner=run_import, sample: int | None = None,
          seed: int = 0) -> dict:
    from sqlalchemy import text

    rules = rules or load_rules()
    root = root or data_root()
    with engine.begin() as conn:
        vid = pick_skeleton(conn, skeleton)
        build_id = conn.execute(text("INSERT INTO atlas_graph_builds (status, skeleton_version_id, rules_version) VALUES ('building', :v, :r) "
                                     "RETURNING build_id"), {"v": vid, "r": rules["version_rules"]}).scalar()
    build_dir = root / "builds" / f"b{build_id}"
    try:
        for sub in ("csv", "data", "logs"):
            (build_dir / sub).mkdir(parents=True, exist_ok=False)  # 已存在就报错，不覆盖
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))  # 整份图同一时刻的快照
            conn.execute(text("SET LOCAL statement_timeout = '900s'"))
            exp = export_csv(conn, vid, build_dir / "csv", rules, sample=sample, seed=seed)
            conn.rollback()
        out: Out = exp["out"]
        manifest = write_manifest(out, build_dir / "csv")
        if not manifest:
            raise RuntimeError("导出是空的")
        code, log = runner(import_command(build_dir, build_id, manifest, rules))
        parsed = parse_import_output(log)
        want_nodes, want_rels = sum(out.nodes.values()), sum(out.rels.values())
        imported_ok = code == 0 and parsed["nodes"] == want_nodes and parsed["relationships"] == want_rels
        counts = {"nodes": dict(out.nodes), "rels": dict(out.rels), "tiers": {t: dict(v) for t, v in out.tiers.items()}}
        checks = {"A1": exp["a1"], "skeleton_rels": exp["rel_check"], "import": {"exit": code, **parsed, "expected_nodes": want_nodes,
                                                                                "expected_rels": want_rels, "ok": imported_ok}}
        status = "built" if imported_ok else "failed"
        with engine.begin() as conn:
            conn.execute(text(
                "UPDATE atlas_graph_builds SET status=:s, built_at=NOW(), skeleton_label=:l, skeleton_license=:lic, data_dir=:d, "
                "source_mark=CAST(:m AS jsonb), counts=CAST(:c AS jsonb), skipped=CAST(:k AS jsonb), by_rule=CAST(:b AS jsonb), "
                "not_connected=CAST(:n AS jsonb), checks=CAST(:ch AS jsonb), import_log=:lg WHERE build_id=:i"),
                {"s": status, "l": exp["label"], "lic": exp["license"], "d": str(build_dir / "data"), "i": build_id,
                 "m": json.dumps(exp["source_mark"], default=str), "c": json.dumps(counts),
                 "k": json.dumps({t: dict(v) for t, v in out.skipped.items()}, ensure_ascii=False),
                 "b": json.dumps(dict(out.by_rule), ensure_ascii=False), "n": json.dumps(exp["not_connected"], ensure_ascii=False),
                 "ch": json.dumps(checks), "lg": log[-4000:]})
    except Exception:
        with engine.begin() as conn:
            conn.execute(text("UPDATE atlas_graph_builds SET status='failed' WHERE build_id=:i"), {"i": build_id})
        raise
    return {"ok": imported_ok, "build_id": build_id, "status": status, "skeleton": exp["label"], "nodes": counts["nodes"], "rels": counts["rels"],
            "没建(带不出出处)": {t: dict(v) for t, v in out.skipped.items()}, "按规则不画": dict(out.by_rule),
            "缺日期的事实线": dict(out.date_missing), "未接入": exp["not_connected"], "A1": exp["a1"], "骨架线对账": exp["rel_check"],
            "药对象并进骨架药": exp["mapped_drugs"], "import": checks["import"], "data_dir": str(build_dir / "data"),
            "小批": exp["source_mark"].get("sample"), "来路五档": counts["tiers"], "底图记录": exp["skeleton_record"],
            "药门": exp["source_mark"]["drug_gate"]}


# ── diff / switch / purge / status ────────────────────────────────────
def _build_row(conn, build_id: int):
    from sqlalchemy import text

    r = conn.execute(text("SELECT * FROM atlas_graph_builds WHERE build_id=:i"), {"i": build_id}).mappings().first()
    if not r:
        raise RuntimeError(f"没有这份图：{build_id}")
    return r


def diff(engine, build_id: int) -> dict:
    from sqlalchemy import text

    with engine.connect() as conn:
        new = _build_row(conn, build_id)
        act = conn.execute(text("SELECT * FROM atlas_graph_builds WHERE status='active'")).mappings().first()
    out = {"build_id": build_id, "status": new["status"], "active_build_id": act["build_id"] if act else None, "nodes": {}, "rels": {}}
    for part in ("nodes", "rels"):
        a = (act["counts"] if act else {}).get(part, {})
        b = new["counts"].get(part, {})
        for k in sorted(set(a) | set(b)):
            out[part][k] = {"active": a.get(k, 0), "new": b.get(k, 0), "diff": b.get(k, 0) - a.get(k, 0)}
    return out


def is_sample(row) -> bool:
    """这份图是不是小批建的（build --sample 记在 source_mark.sample 里）。"""
    return bool(((row or {}).get("source_mark") or {}).get("sample"))


def purgeable(row) -> bool:
    """能不能删：retired、failed 的；还有没切过（built）的小批，验完就删。"""
    return row["status"] in ("retired", "failed") or (row["status"] == "built" and is_sample(row))


def ctl_service(action: str) -> int:
    return subprocess.run(["systemctl", "--user", action, APP.GRAPH_SERVICE], capture_output=True, text=True, timeout=180).returncode


def point(link: Path, target: Path | None) -> None:
    """把软链接指到 target（没有 target 就去掉软链接）。只动 active、previous 这两个固定名字的软链接。"""
    assert link.name in ("active", "previous")
    if link.is_symlink() or link.exists():
        link.unlink()
    if target is not None:
        link.symlink_to(target)


def live_counts() -> dict:
    from core_engine import graph_query

    return graph_query.counts()


def switch(engine, build_id: int, confirm: str, root: Path | None = None, ctl=ctl_service, counts_fn=live_counts, wait_seconds: int = 120) -> dict:
    """换到这一份：改状态、改软链接、重启服务、数点数对；起不来或对不上就整体回滚（软链接、服务、状态）。"""
    from sqlalchemy import text

    root = root or data_root()
    if not confirm.strip():
        raise RuntimeError("切换要写说明（--confirm），人认了哪些差异")
    with engine.connect() as conn:
        new = _build_row(conn, build_id)
        old_active = conn.execute(text("SELECT build_id, data_dir FROM atlas_graph_builds WHERE status='active'")).first()
        old_prev = conn.execute(text("SELECT build_id, data_dir FROM atlas_graph_builds WHERE status='previous'")).first()
    if new["status"] != "built":
        raise RuntimeError(f"只能切换 built 的（这份是 {new['status']}）")
    if is_sample(new):
        raise RuntimeError("小批建的图（build --sample）只用来验重建和删掉，不许切成在用")
    new_dir = Path(new["data_dir"])
    ctl("stop")
    point(root / "active", new_dir)
    point(root / "previous", Path(old_active[1]) if old_active else None)
    ctl("start")
    ok, got = False, {}
    for _ in range(max(1, wait_seconds // 3)):
        try:
            got = counts_fn()
            ok = bool(got) and got.get("nodes") == new["counts"]["nodes"] and got.get("rels") == new["counts"]["rels"]
            break
        except Exception:
            time.sleep(3)
    if not ok:  # 回滚：软链接改回、起旧的、新的标 failed
        ctl("stop")
        point(root / "active", Path(old_active[1]) if old_active else None)
        point(root / "previous", Path(old_prev[1]) if old_prev else None)
        if old_active:
            ctl("start")
        with engine.begin() as conn:
            conn.execute(text("UPDATE atlas_graph_builds SET status='failed' WHERE build_id=:i"), {"i": build_id})
        return {"ok": False, "build_id": build_id, "error": "switch_failed_rolled_back", "live": got}
    with engine.begin() as conn:
        conn.execute(text("UPDATE atlas_graph_builds SET status='retired' WHERE status='previous'"))
        conn.execute(text("UPDATE atlas_graph_builds SET status='previous' WHERE status='active'"))
        conn.execute(text("UPDATE atlas_graph_builds SET status='active', activated_at=NOW(), confirm_note=:n WHERE build_id=:i"),
                     {"n": confirm, "i": build_id})
    return {"ok": True, "active": build_id, "previous": old_active[0] if old_active else None,
            "retired": old_prev[0] if old_prev else None}


def purge(engine, build_id: int, root: Path | None = None) -> dict:
    """只收 retired（或 failed）的：逐文件删这一份的目录。路径必须在 builds/ 下、名字是 b<数字>，核过 realpath；不用 rm -rf。"""
    from sqlalchemy import text

    root = (root or data_root()) / "builds"
    with engine.connect() as conn:
        row = _build_row(conn, build_id)
    if not purgeable(row):
        raise RuntimeError(f"只能清 retired 或 failed 的，或者没切过的小批（这份是 {row['status']}）")
    target = root / f"b{build_id}"
    if not re.fullmatch(r"b\d+", target.name) or not target.exists():
        raise RuntimeError("目录不存在或名字不对")
    real_root, real = os.path.realpath(root), os.path.realpath(target)
    if os.path.dirname(real) != real_root:
        raise RuntimeError("目录不在 builds/ 下")
    files = dirs = 0
    for base, dnames, fnames in os.walk(real, topdown=False, followlinks=False):
        for f in fnames:
            os.unlink(os.path.join(base, f))
            files += 1
        for d in dnames:
            p = os.path.join(base, d)
            os.unlink(p) if os.path.islink(p) else os.rmdir(p)
            dirs += 1
    os.rmdir(real)
    with engine.begin() as conn:
        conn.execute(text("UPDATE atlas_graph_builds SET data_dir=NULL WHERE build_id=:i"), {"i": build_id})
    return {"ok": True, "purged": build_id, "files": files, "dirs": dirs}


def status(engine) -> dict:
    from sqlalchemy import text

    with engine.connect() as conn:
        rows = conn.execute(text("SELECT build_id, status, built_at, skeleton_label, skeleton_license, activated_at, counts, not_connected "
                                 "FROM atlas_graph_builds ORDER BY build_id DESC LIMIT 10")).mappings().all()
    return {"builds": [{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in r.items()} for r in rows]}


# ── audit（A6）────────────────────────────────────────────────────────
WRITE_CYPHER = re.compile(r"(?i)\b(MERGE\b|DETACH\s+DELETE|CREATE\s*\(|SET\s+\w+\.\w+\s*=|execute_write|write_transaction|LOAD\s+CSV)")
CYPHER_FILE = re.compile(r"MATCH\s*\(|from neo4j|import neo4j")
CONNECT_WORDS = re.compile(r"bolt://|neo4j://|GRAPH_BOLT_URL|17687")


def audit(repo: Path = REPO, bioradar: Path | None = None) -> dict:
    """写图的语句不许出现在 graph_build.py 以外（测试和本命令自己除外）；图的连接地址不许出现在 graph_query.py、config/settings.py、
    本文件和测试以外；雷达仓库里搜不到图的连接地址。"""
    allow_write = {"core_engine/graph_build.py", "core_engine/graph_query.py", "tests/test_graph.py"}  # 本文件里只有正则，没有 Cypher
    allow_connect = {"core_engine/graph_build.py", "core_engine/graph_query.py", "config/settings.py", "tests/test_graph.py", "ops/atlas-graph.service"}
    write_hits, connect_hits = [], []
    for p in sorted(repo.rglob("*")):
        rel = p.relative_to(repo).as_posix()
        if not p.is_file() or p.suffix not in (".py", ".service", ".sh") or rel.startswith((".venv/", ".git/")):
            continue
        body = p.read_text(encoding="utf-8", errors="ignore")
        if rel not in allow_write and CYPHER_FILE.search(body) and WRITE_CYPHER.search(body):  # 只看带 Cypher 或驱动的文件
            write_hits.append(rel)
        if rel not in allow_connect and CONNECT_WORDS.search(body):
            connect_hits.append(rel)
    query_src = (repo / "core_engine" / "graph_query.py").read_text(encoding="utf-8")
    query_writes = bool(re.search(r"execute_write|write_transaction|\bsession\.run\(", query_src))
    radar_hits = []
    if bioradar and bioradar.exists():
        for p in bioradar.rglob("*"):
            if p.is_file() and p.suffix in (".py", ".json", ".yaml", ".yml", ".env", ".toml", ".sh", ".service", ".ts", ".md"):
                if ".git/" in p.as_posix() or "/node_modules/" in p.as_posix() or ".venv" in p.parts:
                    continue
                if CONNECT_WORDS.search(p.read_text(encoding="utf-8", errors="ignore")):
                    radar_hits.append(p.as_posix())
    ok = not write_hits and not connect_hits and not query_writes and not radar_hits
    return {"ok": ok, "write_statements_outside_build": write_hits, "connect_address_outside": connect_hits,
            "graph_query_has_write": query_writes, "bioradar_hits": radar_hits}


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m core_engine.graph_build")
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("--skeleton", required=True, help="骨架版本号（如 3.2）或 version_id")
    b.add_argument("--sample", type=int, default=None, help="小批：按 --seed 随机取 N 个试验（不是前 N 个）连同它们的线；不许切成在用")
    b.add_argument("--seed", type=int, default=0)
    sub.add_parser("diff").add_argument("build_id", type=int)
    s = sub.add_parser("switch")
    s.add_argument("build_id", type=int)
    s.add_argument("--confirm", required=True)
    sub.add_parser("purge").add_argument("build_id", type=int)
    sub.add_parser("status")
    sub.add_parser("audit").add_argument("--bioradar", default=None)
    args = parser.parse_args(argv)
    try:
        if args.command == "audit":
            result = audit(bioradar=Path(args.bioradar) if args.bioradar else None)
        else:
            from db.session import get_engine

            engine = get_engine()
            result = {"build": lambda: build(engine, args.skeleton, sample=args.sample, seed=args.seed) if args.command == "build" else None,
                      "diff": lambda: diff(engine, args.build_id), "switch": lambda: switch(engine, args.build_id, args.confirm),
                      "purge": lambda: purge(engine, args.build_id), "status": lambda: status(engine)}[args.command]()
    except Exception as e:  # 不打印连接串和口令，只报错误类型和说明
        logger.error(f"[graph_build] 失败：{type(e).__name__}：{e}")
        print(json.dumps({"error": f"{args.command}_failed", "kind": type(e).__name__, "message": str(e)[:300]}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
