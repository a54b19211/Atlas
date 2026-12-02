"""
药名这条线的消歧流程（M52）。沿用 disambiguation/ 的六步次序和"已核实才自动认"的门，补五样（强编号加代号和公开库编号、
别名精确命中也过门、代号不走向量、对得上检查、关掉"第二次命中自动通过"）。引擎原有文件不改。

  Step 1 强编号：公开库编号（DrugBank、ChEMBL、NCI 术语库）、研发代号（去连字符空格转大写）
  Step 2 别名精确：骨架药别名、NCI 名字、ChEMBL 名字、登记库别名栏并排的名字（已核实）；旧字典里没核实的只当候选
  Step 3 类型规则：药没有额外规则（旧的只认 CAS 号和批准文号，登记库没有）
  Step 4-6 向量召回、精排、模型：药名这条线做成开关（SWITCHES），这一轮关着，不是删掉
  对得上检查（M52-R5）：按纯代号在外部库命中的，过病种大类和形式两道，不过的不认

纯函数：数据由调用方一次读进 DrugIndex，这里不连库。
"""
import re
import unicodedata
from dataclasses import dataclass, field

from core_engine.objects import _tail_regex, find_dev_codes, load_drug_words, normalize_name
from disambiguation import name_gate
from disambiguation.models import (
    STATUS_AMBIGUOUS, STATUS_AUTO_MATCHED, STATUS_NEW_ENTITY, CandidateEntity, DisambiguationResult,
)

# 向量召回、精排、模型这三步对药名做成开关（M52 裁定第 2 条）：这一轮全关。打开要有骨架别名的向量，现在没有。
SWITCHES = {"vector_recall": False, "reranker": False, "llm": False}
NS_ORDER = ("skeleton", "chembl", "ncit")  # 同一个药在几个库都有命中时取靠前的库当锚点

DB_ID = re.compile(r"^DB\d{5}$", re.I)
CHEMBL_ID = re.compile(r"^CHEMBL\d+$", re.I)
NCIT_ID = re.compile(r"^C\d{3,7}$", re.I)
CODE_SHAPE = re.compile(r"^(?P<l>[A-Za-z]{1,6})(?:[\s-]+(?P<l2>[A-Za-z]))?[\s-]*(?P<d>\d{2,9})(?P<s>-\d{1,4}|[A-Za-z]{0,2})$")


@dataclass
class DrugIndex:
    """启动时一次读进内存的查找表。名字都是 normalize_name 之后的写法。"""
    skeleton: dict = field(default_factory=lambda: {"name": "OptimusKG", "version": ""})
    skel_names: dict = field(default_factory=dict)      # 名字 -> {节点编号}
    skel_compact: dict = field(default_factory=dict)    # 代号紧凑写法 -> {节点编号}
    skel_ids: dict = field(default_factory=dict)        # 大写编号（DB00072、CHEMBL…）-> 节点编号
    skel_type: dict = field(default_factory=dict)       # 节点编号 -> 骨架药类型
    skel_name: dict = field(default_factory=dict)       # 节点编号 -> 节点名字
    pairs: dict = field(default_factory=dict)           # 节点编号 -> (主节点, [两个节点])  同名对 paired
    ncit_names: dict = field(default_factory=dict)      # 名字 -> {NCI 编号}
    ncit_compact: dict = field(default_factory=dict)
    ncit_info: dict = field(default_factory=dict)       # 编号 -> {name, definition, parents, semantic}
    chembl_names: dict = field(default_factory=dict)
    chembl_compact: dict = field(default_factory=dict)
    chembl_info: dict = field(default_factory=dict)     # 编号 -> {name, type}
    own: dict = field(default_factory=dict)             # 名字 -> [(药对象编号, 'name'|'alias')]
    own_compact: dict = field(default_factory=dict)
    legacy: dict = field(default_factory=dict)          # 名字 -> [{dict_id, name}]（旧字典里没核实的 Drug，只当候选）


# ── 代号 ──────────────────────────────────────────────────────────────
def _strip_tails(name: str, words: dict) -> str:
    s = unicodedata.normalize("NFKC", name or "").strip()
    tail = _tail_regex(words)
    while True:
        m = tail.search(s.lower())
        if not m or not s[:m.start()].strip():
            return s
        s = s[:m.start()].strip()


def code_of(name: str, words: dict | None = None, lenient: bool = False) -> str:
    """名字像研发代号就返回去光空格连字符的大写写法，否则空串。比 M10 的 find_dev_codes 宽：SHR A1811、SHR- A1811 也认成 SHRA1811
    （M10 认成 A1811，由项目经理另派人补；补好以后这里的这一步可以保留）。"""
    words = words or load_drug_words()
    s = _strip_tails(name, words)
    m = CODE_SHAPE.match(s)
    if m:
        letters = m.group("l") + (m.group("l2") or "")
        separated = bool(re.search(r"[A-Za-z][\s-]+[A-Za-z0-9]", s))
        if (separated and not lenient and not letters.isupper()) or (len(m.group("l")) == 1 and not m.group("l2") and len(m.group("d")) > 7):
            return ""
        code = re.sub(r"[\s-]+", "", s).upper()
        notc = words.get("not_codes", {})
        lead = re.match(r"[A-Z]*", code).group(0)
        if lead in {x.upper() for x in notc.get("letters", [])} or code in {x.upper() for x in notc.get("fragments", [])}:
            return ""
        return code
    codes = find_dev_codes(s, words)  # 名字里夹着一个代号（别的词陪着）
    return codes[0][0] if len(codes) == 1 else ""


# ── 锚点 ──────────────────────────────────────────────────────────────
def _node_scheme(node_id: str) -> tuple[str, str]:
    if ":" in node_id:
        scheme, value = node_id.split(":", 1)
        return scheme.lower(), value
    return ("chembl" if node_id.startswith("CHEMBL") else "other"), node_id


def skel_anchor(idx: DrugIndex, node_id: str) -> dict:
    primary, both = idx.pairs.get(node_id, (node_id, [node_id]))
    scheme, value = _node_scheme(primary)
    return {"type": "skeleton", "skeleton": idx.skeleton["name"].lower(), "version": idx.skeleton["version"],
            "node_ids": list(both), "id_scheme": scheme, "id_value": value, "key": "skeleton:" + primary}


def chembl_anchor(idx: DrugIndex, chembl_id: str) -> dict:
    chembl_id = chembl_id.upper()
    if chembl_id in idx.skel_ids:  # 骨架里已有同编号的节点：归到骨架节点
        return skel_anchor(idx, idx.skel_ids[chembl_id])
    return {"type": "chembl", "chembl_id": chembl_id, "key": "chembl:" + chembl_id}


def ncit_anchor(code: str) -> dict:
    return {"type": "ncit", "code": code.upper(), "key": "ncit:" + code.upper()}


def _hit(ns: str, anchor: dict, via: str, name: str, verified: bool = True) -> dict:
    return {"ns": ns, "key": anchor["key"], "anchor": anchor, "via": via, "name": name, "verified": verified}


# ── 第 1 步 强编号 ────────────────────────────────────────────────────
def strong_hits(idx: DrugIndex, raw_names: list[str], codes: list[str]) -> list[dict]:
    hits = []
    for raw in raw_names:
        q = raw.strip().upper()
        if DB_ID.match(q) and q in idx.skel_ids:
            hits.append(_hit("skeleton", skel_anchor(idx, idx.skel_ids[q]), "public_id", raw))
        elif CHEMBL_ID.match(q):
            if q in idx.skel_ids:
                hits.append(_hit("skeleton", skel_anchor(idx, idx.skel_ids[q]), "public_id", raw))
            elif q in idx.chembl_info:
                hits.append(_hit("chembl", chembl_anchor(idx, q), "public_id", raw))
        elif NCIT_ID.match(q) and q in idx.ncit_info:
            hits.append(_hit("ncit", ncit_anchor(q), "public_id", raw))
    for code in codes:
        for node in idx.skel_compact.get(code, ()):
            hits.append(_hit("skeleton", skel_anchor(idx, node), "code", code))
        for cid in idx.chembl_compact.get(code, ()):
            hits.append(_hit("chembl", chembl_anchor(idx, cid), "code", code))
        for c in idx.ncit_compact.get(code, ()):
            hits.append(_hit("ncit", ncit_anchor(c), "code", code))
    return hits


def strip_forms_detail(name: str, cfg: dict, salts: list[str] | None = None) -> tuple[str, list[str], list[str]]:
    """去掉名字开头、结尾的剂型词（词表在 drug_identity.json：form_head_words、form_tail_words，只收纯剂型的词）和括号里的内容；
    salts 不空时再去掉结尾的盐的后缀词。返回 (去后的名字, 去掉的剂型词, 去掉的盐词)。去不动或去光了名字返回空串。只在直接对不上时才退这一步。"""
    s = unicodedata.normalize("NFKC", name or "")
    s = re.sub(r"\s*\([^)]*\)", "", s)
    forms, salt_out = [], []
    head = sorted(cfg.get("form_head_words", []), key=len, reverse=True)
    tailw = sorted(cfg.get("form_tail_words", []), key=len, reverse=True)
    saltw = sorted(salts or [], key=len, reverse=True)
    out = s.strip()
    if head:
        m = re.match(r"(?:" + "|".join(re.escape(w) for w in head) + r")[\s-]+", out, re.I)
        if m and out[m.end():].strip():
            forms.append(m.group(0).strip(" -").lower())
            out = out[m.end():].strip()
    words = tailw + saltw
    if words:
        tail = re.compile(r"(?:^|[\s,-])(" + "|".join(re.escape(w) for w in words) + r")$", re.I)
        while True:
            m = tail.search(out)
            if not m or not out[:m.start()].strip():
                break
            w = m.group(1).lower()
            (salt_out if w in {x.lower() for x in saltw} else forms).append(w)
            out = out[:m.start()].strip()
    changed = out and out.lower() != (name or "").strip().lower()
    return (out if changed else ""), forms, salt_out


def strip_forms(name: str, cfg: dict, salts: list[str] | None = None) -> str:
    return strip_forms_detail(name, cfg, salts)[0]


# ── 第 2 步 别名精确 ──────────────────────────────────────────────────
def alias_hits(idx: DrugIndex, norms: list[str], self_id: str) -> tuple[list[dict], list[dict]]:
    """返回 (已核实的命中, 候选)。我们自己的药对象之间，靠登记库别名栏并排写的名字相连，算官方栏目原样（已核实）；
    旧字典里没核实的只进候选。"""
    hits, cands = [], []
    for n in norms:
        for node in idx.skel_names.get(n, ()):
            hits.append(_hit("skeleton", skel_anchor(idx, node), "alias", n))
        for cid in idx.chembl_names.get(n, ()):
            hits.append(_hit("chembl", chembl_anchor(idx, cid), "alias", n))
        for c in idx.ncit_names.get(n, ()):
            hits.append(_hit("ncit", ncit_anchor(c), "alias", n))
        for oid, _kind in idx.own.get(n, ()):
            if oid != self_id:
                hits.append(_hit("object", {"type": "object", "object_id": oid, "key": "object:" + oid}, "alias_pair", n))
        for row in idx.legacy.get(n, ()):
            cands.append({"kind": "legacy_dict", "ref": str(row["dict_id"]), "name": row["name"], "why_not_auto": "legacy"})
    return hits, cands


# ── 对得上检查（R5）──────────────────────────────────────────────────
def _lib_text(idx: DrugIndex, hit: dict) -> str:
    a = hit["anchor"]
    if a["type"] == "ncit":
        info = idx.ncit_info.get(a["code"], {})
        return " ".join([info.get("name", ""), info.get("definition", ""), *info.get("parents", []), *info.get("semantic", [])]).lower()
    if a["type"] == "chembl":
        info = idx.chembl_info.get(a["chembl_id"], {})
        return f"{info.get('name') or ''} {info.get('type') or ''}".lower()
    if a["type"] == "skeleton":
        return " ".join(str(idx.skel_type.get(n) or "") for n in a["node_ids"]).lower()
    return ""


def check_hit(idx: DrugIndex, hit: dict, ctx: dict, cfg: dict) -> tuple[bool, dict, str]:
    """(过不过, 两道的结果, 不过的原因)。病种大类：库里说是肿瘤类药，而这个药所有试验都不是肿瘤。
    试验没有适应症编号（ctx.tumor 为 None）这一道记 na，不拦。形式：库里的形式词和登记原文明写的形式词矛盾。"""
    lib = _lib_text(idx, hit)
    checks = {"tumor_class": "na", "form": "na"}
    reasons = []
    lib_tumor = any(w in lib for w in cfg["lib_tumor_markers"]) if hit["anchor"]["type"] == "ncit" else None
    if lib_tumor is not None and ctx.get("tumor") is not None:
        checks["tumor_class"] = "fail" if (lib_tumor and ctx["tumor"] is False) else "pass"
        if checks["tumor_class"] == "fail":
            reasons.append("库里是肿瘤类药，这个药的试验都不是肿瘤")
    text = (ctx.get("text") or "").lower()
    if lib and text:
        checks["form"] = "pass"
        for g in cfg["form_conflict"]:
            lw, tw = [w for w in g["lib"] if w in lib], [w for w in g["text"] if w in text]
            if lw and tw:
                checks["form"] = "fail"
                reasons.append(f"库里的形式（{lw[0]}）和登记原文（{tw[0]}）矛盾")
                break
    return not reasons, checks, "；".join(reasons)


def _merge_same_drug(allhits: list[dict], keys: set[str], idx: DrugIndex, cfg: dict) -> tuple[set[str], dict | None]:
    """骨架里同一个药的几个节点是不是同一个药（产品 11-30 夜裁定第 1、3 条；12-02 起只出候选，不自动并，结果记在 identity.merge_candidate 里）：
    1. rxnorm_ingredient：恰好一个 ChEMBL 节点加若干个同名 RxNorm 成分节点，挂到 ChEMBL 那个节点上（Paclitaxel 的 CHEMBL428647 和 RXNORM:56946）。
    2. hydrate_or_salt：两个以上 ChEMBL 节点，名字去掉 anhydrous、hydrate 这类词和盐的后缀后相同，并且恰好一个节点的名字本来就不带这些词：
       挂到不带这些词的那个节点上，靶点取各节点的合集（node_ids 里都带着）。其余情形（有两个以上 ChEMBL 节点又不是这种）仍转人工。"""
    anchors = {h["key"]: h["anchor"] for h in allhits if h["key"] in keys}
    chembl = [k for k, a in anchors.items() if a["id_scheme"] == "chembl"]
    rx = [k for k, a in anchors.items() if a["id_scheme"] == "rxnorm"]
    if not chembl or len(chembl) + len(rx) != len(keys):
        return keys, None
    if len(chembl) == 1:
        main, rule = chembl[0], "rxnorm_ingredient"
    else:
        drop = set(cfg.get("salt_words", [])) | set(cfg.get("hydrate_words", []))
        base = {}
        for k in chembl:
            n = normalize_name(idx.skel_name.get(anchors[k]["node_ids"][0]) or "")
            base[k] = (" ".join(t for t in n.split() if t not in drop), n)
        plain = [k for k, (b, n) in base.items() if b == n]
        if len({b for b, _ in base.values()}) != 1 or len(plain) != 1:
            return keys, None
        main, rule = plain[0], "hydrate_or_salt"
    nodes = list(dict.fromkeys(anchors[main]["node_ids"] + [n for k, a in anchors.items() if k != main for n in a["node_ids"]]))
    # 只出候选（产品 12-02 按 M68 总规矩裁定）：规则提的"这几个节点是同一个药"不自动连；调用方转人工、进等人核清单
    return keys, {"rule": rule, "main": nodes[0], "nodes": nodes, "names": [idx.skel_name.get(n) or n for n in nodes]}


def _library_gate(idx: DrugIndex, hit: dict) -> str:
    """名字或别名对上的命中，对面是不是药：NCI 概念要有药类语义类型，名字本身不能是剂量/给药方式/组别/对照/药类名。"""
    if hit["via"] not in ("alias", "alias_stripped"):
        return ""
    if hit["ns"] == "ncit" and not name_gate.ncit_ok(idx.ncit_info.get(hit["anchor"]["code"], {}).get("semantic")):
        return "NCI 里这是个非药概念：" + "、".join(idx.ncit_info.get(hit["anchor"]["code"], {}).get("semantic") or ["没有类型"])
    r = name_gate.garbage_reason(hit["name"], "library")
    return f"对面的名字不是药名（{r}）" if r else ""


_NCIT_DRUG_SEM = {"Pharmacologic Substance", "Organic Chemical", "Antibiotic", "Clinical Drug", "Vitamin", "Hormone", "Inorganic Chemical", "Biologically Active Substance"}


def _flat_evidence(idx: DrugIndex, own: str) -> set[str]:
    """名字规整（小写、去连字符空格下划线）后，在底图、ChEMBL、NCI 的别名表里原样写着的，对上的是哪些命中键。研发代号的旁证。"""
    cache = idx.__dict__.get("_flat_cache")
    if cache is None:
        cache = {}
        for table, mk in ((idx.skel_names, lambda n: skel_anchor(idx, n)["key"]), (idx.chembl_names, lambda c: chembl_anchor(idx, c)["key"]),
                          (idx.ncit_names, lambda c: ncit_anchor(c)["key"])):
            for k, vals in table.items():
                f = re.sub(r"[\s\-_]", "", k)
                for v in vals:
                    cache.setdefault(f, set()).add(mk(v))
        idx.__dict__["_flat_cache"] = cache
    return cache.get(re.sub(r"[\s\-_]", "", normalize_name(own)), set())


def _subclass(idx: DrugIndex, chosen: dict, obj: dict, names: list[str], cfg: dict) -> str:
    """自动连的小类（抽检单位）：公开库编号按库分；研发代号分"短（去连字符不足 5 个字符，永远只出候选）"和"有旁证"两类；
    整名全等、去盐后全等按 来路（我们自己的名字对上 / 借了试验别名栏的叫法）× 目标（药库 / NCI 药类 / NCI 蛋白受体类）× 写法（单药 / 多药或说明性写法）分。"""
    via = chosen["via"]
    if via == "public_id":
        n = str(chosen["name"]).upper()
        return "public_id/" + ("drugbank" if DB_ID.match(n) else "chembl" if CHEMBL_ID.match(n) else "ncit" if NCIT_ID.match(n) else "other")
    if via == "code":
        return "dev_code/short" if len(re.sub(r"[^A-Za-z0-9]", "", str(chosen["name"]))) < 5 else "dev_code/corroborated"
    tier = "exact" if via == "alias" else "stripped"
    own = {normalize_name(n) for n in names}
    if via == "alias_stripped":
        salts = cfg.get("salt_words", [])
        own |= {normalize_name(strip_forms(n, cfg, sl) or n) for n in names for sl in (None, salts)}
    source = "own" if chosen["name"] in own else "borrowed"
    a = chosen["anchor"]
    if chosen["ns"] == "ncit":
        sem = set(idx.ncit_info.get(a.get("code", ""), {}).get("semantic") or [])
        target = "ncit_drug" if sem & _NCIT_DRUG_SEM else "ncit_protein"
    else:
        target = "drug_lib"
    return f"{tier}/{source}/{target}/{name_gate.own_text_kind(obj.get('name') or '')}"


# ── 一个名字走完 ──────────────────────────────────────────────────────
def resolve_one(obj: dict, ctx: dict, idx: DrugIndex, cfg: dict, words: dict | None = None) -> dict:
    """obj：{object_id, name, id_scheme, id_value}；ctx：{aliases, tumor, text}。
    返回 {"identity": 说法的值, "method": 说法的来路, "result": DisambiguationResult, "step_log": [...]}"""
    words = words or load_drug_words()
    oid = obj["object_id"]
    names = [n for n in dict.fromkeys([obj.get("name") or "", obj.get("id_value") if obj.get("id_scheme") == "name" else ""]) if n]
    # 名字门（M68，12-02）：登记库别名栏里的叫法本身不是药名（剂量、给药方式、组别、对照、药类、复方……）的不拿来对
    aliases = [a for a in ctx.get("aliases") or [] if a and not name_gate.garbage_reason(a, "own")]
    raw_all = names + aliases
    codes = []
    for n in raw_all + ([obj["id_value"]] if obj.get("id_scheme") == "dev_code" else []):
        c = code_of(n, words)
        if c and c not in codes:
            codes.append(c)
    own_is_code = bool(code_of(obj.get("name") or "", words)) or obj.get("id_scheme") == "dev_code"
    norms = list(dict.fromkeys(normalize_name(n) for n in raw_all if normalize_name(n)))
    log = []

    hits = strong_hits(idx, raw_all, codes)                      # 第 1 步
    log.append(("step1_strong_id", [(h["ns"], h["key"], h["via"]) for h in hits]))
    ahits, cands = alias_hits(idx, norms, oid)                   # 第 2 步
    log.append(("step2_exact_alias", [(h["ns"], h["key"], h["via"]) for h in ahits]))
    log.append(("step3_rules", "药没有额外规则"))
    log.append(("step4_6", "向量、精排、模型：药名这条线关着" if not any(SWITCHES.values()) else "开"))
    allhits = hits + ahits
    candidates = list(cands)
    stripped_info, merge_info = None, None
    if not any(h["ns"] in NS_ORDER for h in allhits) and not any(h["ns"] == "object" for h in allhits):
        # 直接对不上：先去剂型词（Mitoxantrone Hydrochloride Liposome → Mitoxantrone Hydrochloride），再连盐的后缀词一起去。
        # 对上的是同一个有效成分，不是同一个制剂；来路记 alias_stripped，说明里写明去掉了什么。
        for salts in (None, cfg.get("salt_words", [])):
            detail = {normalize_name(r[0]): r for r in (strip_forms_detail(n, cfg, salts) for n in raw_all) if r[0] and normalize_name(r[0])}
            extra, _ = alias_hits(idx, [n for n in detail if n not in norms], oid)
            for h in extra:
                h["via"] = "alias_stripped"
                _, f, sl = detail[h["name"]]
                stripped_info = {"dosage_form": f, "salt": sl}
            if extra:
                allhits += extra
                break

    # 字典或底图一侧的垃圾名字、不是药的概念，不许当连接目标（名字、别名对上的才查；编号对上的不过这道门）
    dropped = []
    kept = []
    for h in allhits:
        why = _library_gate(idx, h)
        if why:
            dropped.append((h, why))
        else:
            kept.append(h)
    allhits = kept
    gate_cands = [{"kind": h["ns"], "ref": h["key"], "name": h["name"], "why_not_auto": "gate_library", "why": why} for h, why in dropped]

    chosen, step, also, ambiguous = None, "none", [], None
    for ns in NS_ORDER:                                          # "已核实才自动认"的门：库里的命中都是已核实的
        keys = {h["key"] for h in allhits if h["ns"] == ns and h["verified"]}
        if ns == "skeleton" and len(keys) > 1:
            _, merge_info = _merge_same_drug(allhits, keys, idx, cfg)
        if len(keys) > 1 and chosen is None:
            ambiguous = (ns, sorted(keys))
            break
        if len(keys) > 1:
            also += sorted(keys)
        elif keys and chosen is None:
            h = next(x for x in allhits if x["ns"] == ns and x["verified"])
            chosen = h
        elif keys:
            also += sorted(keys)
    pairs = sorted({h["anchor"]["object_id"] for h in allhits if h["ns"] == "object"})

    if ambiguous:
        candidate = ambiguous[0] == "skeleton" and merge_info is not None
        for key in ambiguous[1]:
            candidates.append({"kind": ambiguous[0], "ref": key, "name": "", "why_not_auto": "merge_candidate" if candidate else "ambiguous"})
        reason = (f"底图上几个节点可能是同一个药（{merge_info['rule']}），只出候选，转人工" if candidate
                  else f"同一个库（{ambiguous[0]}）里对上不止一个药，转人工")
        ident = _identity("human", {"type": "human"}, "alias_exact", reason, norms[0] if norms else "", candidates)
        if candidate:
            ident["merge_candidate"] = merge_info
        return _out(ident, "registry", STATUS_AMBIGUOUS, "", 0.0, log)

    if chosen and chosen["via"] in ("alias", "alias_stripped"):  # 我们这边的名字本身不像一个具体的药名：不自动连，出候选
        bad = next(((n, r) for n in names for r in [name_gate.garbage_reason(n, "own")] if r), None)
        if bad:
            candidates.append({"kind": chosen["ns"], "ref": chosen["key"], "name": chosen["name"], "why_not_auto": "gate_name", "why": bad[1]})
            ident = _identity("human", {"type": "human"}, "gate", f"名字不像一个具体的药名（{bad[1]}），不自动连，出候选", chosen["name"], candidates)
            ident["gate"] = {"side": "own", "reason": bad[1], "version": name_gate.load_gate()["version"]}
            return _out(ident, "registry", STATUS_AMBIGUOUS, "", 0.0, log)
        own_ = obj.get("name") or ""
        if name_gate.isotopes_of(own_) != name_gate.isotopes_of(chosen["name"]):
            candidates.append({"kind": chosen["ns"], "ref": chosen["key"], "name": chosen["name"], "why_not_auto": "gate_name", "why": "同位素标记不同"})
            ident = _identity("human", {"type": "human"}, "gate", "同位素标记不同，不自动连，出候选", chosen["name"], candidates)
            ident["gate"] = {"side": "own", "reason": "同位素标记不同", "version": name_gate.load_gate()["version"]}
            return _out(ident, "registry", STATUS_AMBIGUOUS, "", 0.0, log)
    if chosen and chosen["via"] == "code":
        # 研发代号不是硬编号（产品 12-02）：只算规则候选里单独一小类。提候选要：整串一致（规整大小写、连字符、空格后名字就是这个代号）、
        # 底图或字典的别名表里有这种写法作旁证（同一申办方的旁证本版没有数据）、不是复方、同位素一致、对面是药。
        a_ = chosen["anchor"]
        lib = (idx.skel_name.get((a_.get("node_ids") or [""])[0]) or "") if a_["type"] == "skeleton" else \
              (idx.chembl_info.get(a_.get("chembl_id", ""), {}).get("name") or "") if a_["type"] == "chembl" else idx.ncit_info.get(a_.get("code", ""), {}).get("name", "")
        own = obj.get("name") or obj.get("id_value") or ""
        bad = name_gate.hard_id_reason(own, chosen["name"], code_of(own, words), lib, idx.ncit_info.get(a_.get("code", ""), {}).get("semantic"), a_["type"] == "ncit")
        if bad:
            candidates.append({"kind": chosen["ns"], "ref": chosen["key"], "name": lib or chosen["name"], "why_not_auto": "gate_hard_id", "why": bad})
            ident = _identity("human", {"type": "human"}, "gate", f"代号命中但不提候选（{bad}）", lib or chosen["name"], candidates)
            ident["gate"] = {"side": "hard_id", "reason": bad, "version": name_gate.load_gate()["version"]}
            return _out(ident, "registry", STATUS_AMBIGUOUS, "", 0.0, log)
        if chosen["key"] not in _flat_evidence(idx, own):
            ident = _identity("new", {"type": "new"}, "none", "代号对上了，但底图或字典的别名表里没有这种写法作旁证，不提候选", "", candidates)
            return _out(ident, "registry", STATUS_NEW_ENTITY, "", 0.0, log)
    if not chosen and not ambiguous and dropped:  # 能对上的都是垃圾名字或不是药的概念：只出候选
        why = dropped[0][1]
        ident = _identity("human", {"type": "human"}, "gate", f"对面不是药（{why}），不当连接目标，出候选", dropped[0][0]["name"], candidates + gate_cands)
        ident["gate"] = {"side": "library", "reason": why, "version": name_gate.load_gate()["version"]}
        return _out(ident, "registry", STATUS_AMBIGUOUS, "", 0.0, log)
    if chosen:
        step = "strong_id" if chosen["via"] in ("public_id", "code") else "alias_exact"
        stripped = chosen["via"] == "alias_stripped"
        # 对得上检查：按纯代号在外部库命中的（名字本身是代号、命中靠代号）
        if chosen["via"] == "code" and own_is_code:
            ok, checks, why = check_hit(idx, chosen, ctx, cfg)
            if not ok:
                candidates.append({"kind": chosen["ns"], "ref": chosen["key"], "name": chosen["name"], "why_not_auto": "check_failed"})
                ident = _identity("rejected_by_check", {"type": "new"}, "check", why, chosen["name"], candidates, checks)
                return _out(ident, "registry", STATUS_NEW_ENTITY, "", 0.0, log)
        else:
            checks = {"tumor_class": "na", "form": "na"}
        ident = _identity("matched", chosen["anchor"], step, f"{chosen['via']} 命中 {chosen['name']}" + ("（去掉了剂型词或盐的后缀词）" if stripped else ""), chosen["name"], candidates, checks)
        if also:
            ident["also"] = sorted(set(also))
        ident["subclass"] = _subclass(idx, chosen, obj, names, cfg)  # 规则按小类分，每个小类单独抽检、单独转自动连（M68，12-02）
        ident["via"] = chosen["via"]  # 怎么对上的：public_id、code（硬编号）、alias（整名全等）、alias_stripped（去剂型词和成盐写法后全等）；抽检按它分层
        if stripped:
            ident["dosage_form"], ident["salt"] = stripped_info["dosage_form"], stripped_info["salt"]  # 另记剂型；对象上的原名不改
        status = STATUS_AUTO_MATCHED
        return _out(ident, "public_db", status, chosen["anchor"].get("key", ""), 0.99 if step == "strong_id" else 0.95, log,
                    step_name="step1_strong_id" if step == "strong_id" else "step2_exact_alias")

    if pairs:                                                    # 登记库别名栏并排写的名字：写法相近，只出候选（drug.possibly_same 待人核），不自动连
        ident = _identity("new", {"type": "new"}, "alias_pair", "和别的药对象并排写在登记库别名栏里，可能是同一个药，只出候选", "", candidates)
        ident["paired_with"] = [p for p in sorted({oid, *pairs}) if p != oid]
        return _out(ident, "registry", STATUS_NEW_ENTITY, "", 0.0, log)

    ident = _identity("new", {"type": "new"}, "none", "没有对上骨架、公开库或已有的药，新建骨架外的药", "", candidates)
    return _out(ident, "registry", STATUS_NEW_ENTITY, "", 0.0, log)


def _identity(status, anchor, step, reason, matched_name, candidates, checks=None) -> dict:
    anchor = {k: v for k, v in anchor.items() if k != "key"}
    return {"anchor": anchor, "status": status, "step": step, "reason": reason, "matched_name": matched_name,
            "candidates": candidates[:10], "checks": checks or {"tumor_class": "na", "form": "na"}}


def _out(ident, method, status, _key, confidence, log, step_name="step_none") -> dict:
    res = DisambiguationResult(status=status, confidence=confidence, matched_name=ident["matched_name"], reason=ident["reason"],
                               match_step=step_name,
                               candidates=[CandidateEntity(dict_id=0, name=c.get("name", ""), match_type=c["kind"]) for c in ident["candidates"]])
    return {"identity": ident, "method": method, "result": res, "step_log": log}


# ── 试验是不是肿瘤 ────────────────────────────────────────────────────
def tumor_of(mesh_ids: list[str], ancestors: list[str], condition_text: str, cfg: dict) -> bool | None:
    """有 MeSH 编号：本身或上级在肿瘤根下算是，否则不是；没有编号：用适应症原文关键词先试一道，认出来算是，认不出是 None（未知）。"""
    roots = set(cfg["tumor_roots"])
    if roots & set(mesh_ids or []) or roots & set(ancestors or []):
        return True
    if mesh_ids:
        return False
    t = (condition_text or "").lower()
    return True if any(k in t for k in cfg["tumor_keywords"]) else None
