"""认药的名字门（M68，12-02）。词表在 ontology/drug_name_gate.json。

garbage_reason(name, side)：名字过不了门返回一句原因，过了返回空串。
  side="own"     我们这边的名字（对象名、登记库别名栏里的叫法）：剂量/给药方式/剂型、组别、给药计划、对照和方案、药类名、复方、说明性长句都不是一个具体的药名；
  side="library" 字典或底图一侧的名字（别名、概念名）：同样的前几条，复方不拦（Truvada 这类复方药本来就有名字）。
ncit_ok(semantic)：NCI 概念的语义类型里至少有一个是药类（不是基因、给药方式、剂型、分类、对照这类）才许当连接目标。
这些只用在整名全等、去盐后全等两级；硬编号（公开库编号、规范化后的研发代号）不过这道门。
"""
import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

GATE_FILE = Path(__file__).resolve().parents[1] / "ontology" / "drug_name_gate.json"
TOKEN = re.compile(r"[a-z]+|\d+(?:\.\d+)?")
CODE_LIKE = re.compile(r"(?<![a-z0-9])[a-z]{1,6}[- ]?\d{2,}[a-z]{0,2}(?![a-z0-9])")  # 研发代号的样子（q21d 这类给药计划另由下面的规则拦）


@lru_cache(maxsize=1)
def load_gate(path: Path = GATE_FILE) -> dict:
    g = json.loads(path.read_text(encoding="utf-8"))
    g["_stop"] = set(g["units"]) | set(g["route_form_words"])
    g["_class"] = set(g["class_words"])
    g["_group"] = re.compile(g["group_pattern"])
    g["_sched"] = re.compile(g["schedule_pattern"])
    g["_control"] = [re.compile(r"(?<![a-z0-9])" + re.escape(p) + r"(?![a-z0-9])") for p in g["control_phrases"]]
    g["_endpoint"] = [re.compile(p) for p in g["own_endpoint_patterns"]]
    return g


def garbage_reason(name: str, side: str = "own") -> str:
    g = load_gate()
    s = unicodedata.normalize("NFKC", name or "").strip().lower()
    if not s:
        return "空名字"
    bare = re.sub(r"[()\[\],.;:®™*]+", " ", s.replace("/", " / ")).strip()
    tokens = TOKEN.findall(s)
    has_code = bool(CODE_LIKE.search(s))
    if not has_code and not any(t.isalpha() and t not in g["_stop"] for t in tokens):
        return "只是剂量、给药方式或剂型"
    if g["_group"].match(re.sub(r"\s+", " ", bare)):
        return "组别或阶段的标签"
    if g["_sched"].match(s) or (any(g["_sched"].match(t) for t in tokens) and all(g["_sched"].match(t) or t in g["_stop"] or not t.isalpha() for t in tokens)):
        return "给药计划写法"
    if any(p.search(s) for p in g["_control"]):
        return "对照、标准治疗或方案的说法"
    if not has_code and any(t in g["_class"] for t in tokens):
        return "药类名，不是一个具体的药"
    if side == "own":
        outer = re.sub(r"\([^()]*\)|\[[^\[\]]*\]", " ", s)  # 括号里写的是剂量、成分、编号说明，不算
        if any(sep in outer for sep in g["own_combo_separators"]):
            return "复方或多个药写在一起"
        if re.match(r"^(a|an|the)\s", s):
            return "说明性的句子，不是药名"
        if len([t for t in TOKEN.findall(outer) if t.isalpha()]) > g["own_max_tokens"]:
            return "太长，是说明不是药名"
        if any(p.search(s) for p in g["_endpoint"]):
            return "疗效指标或时间点的写法"
    return ""


def ncit_ok(semantic: list[str] | None) -> bool:
    allow = set(load_gate()["ncit_semantic_allow"])
    return any(x in allow for x in (semantic or []))
