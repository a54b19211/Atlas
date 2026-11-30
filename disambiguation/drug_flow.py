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


def strip_forms(name: str, cfg: dict, salts: list[str] | None = None) -> str:
    """去掉名字结尾的剂型词（liposome、capsule、controlled-release tablets……，词表在 drug_identity.json 的 form_tail_words）和括号里的内容；
    salts 不空时再去掉盐的后缀词。去不动或去光了返回空串。只在直接对不上时才退这一步。"""
    s = unicodedata.normalize("NFKC", name or "")
    s = re.sub(r"\s*\([^)]*\)", "", s)
    words = sorted(cfg.get("form_tail_words", []), key=len, reverse=True) + list(salts or [])
    if not words:
        return ""
    tail = re.compile(r"(?:^|[\s,-])(?:" + "|".join(re.escape(w) for w in words) + r")$", re.I)
    out = s.strip()
    while True:
        m = tail.search(out)
        if not m or not out[:m.start()].strip():
            break
        out = out[:m.start()].strip()
    return out if out and out.lower() != (name or "").strip().lower() else ""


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


def _merge_rxnorm(allhits: list[dict], keys: set[str]) -> set[str]:
    """骨架里同一个药常有两个节点：一个 ChEMBL 编号的，一个 RxNorm 成分节点（Paclitaxel 的 CHEMBL428647 和 RXNORM:56946）。
    M51 的同名对只配 DrugBank 和 ChEMBL，RxNorm 没配。这里：恰好一个 ChEMBL 锚点、其余全是 RxNorm 锚点时，算一个药，
    RxNorm 节点并进主锚点的 node_ids；有两个以上 ChEMBL 节点的仍然是歧义（转人工）。"""
    anchors = {h["key"]: h["anchor"] for h in allhits if h["key"] in keys}
    chembl = [k for k, a in anchors.items() if a["id_scheme"] == "chembl"]
    rx = [k for k, a in anchors.items() if a["id_scheme"] == "rxnorm"]
    if len(chembl) == 1 and len(chembl) + len(rx) == len(keys):
        main = anchors[chembl[0]]
        main["node_ids"] = list(dict.fromkeys(main["node_ids"] + [n for k in rx for n in anchors[k]["node_ids"]]))
        for h in allhits:
            if h["key"] in rx:
                h["key"], h["anchor"] = chembl[0], main
        return {chembl[0]}
    return keys


# ── 一个名字走完 ──────────────────────────────────────────────────────
def resolve_one(obj: dict, ctx: dict, idx: DrugIndex, cfg: dict, words: dict | None = None) -> dict:
    """obj：{object_id, name, id_scheme, id_value}；ctx：{aliases, tumor, text}。
    返回 {"identity": 说法的值, "method": 说法的来路, "result": DisambiguationResult, "step_log": [...]}"""
    words = words or load_drug_words()
    oid = obj["object_id"]
    names = [n for n in dict.fromkeys([obj.get("name") or "", obj.get("id_value") if obj.get("id_scheme") == "name" else ""]) if n]
    aliases = [a for a in ctx.get("aliases") or [] if a]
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
    if not any(h["ns"] in NS_ORDER for h in allhits) and not any(h["ns"] == "object" for h in allhits):
        # 直接对不上：先去剂型词（Mitoxantrone Hydrochloride Liposome → Mitoxantrone Hydrochloride），再连盐的后缀词一起去。
        # 对上的是同一个有效成分，不是同一个制剂；来路记 alias_stripped，说明里写明去掉了什么。
        for salts in (None, cfg.get("salt_words", [])):
            stripped = [x for x in (strip_forms(n, cfg, salts) for n in raw_all) if x]
            sn = list(dict.fromkeys(normalize_name(x) for x in stripped if normalize_name(x)))
            extra, _ = alias_hits(idx, [n for n in sn if n not in norms], oid)
            for h in extra:
                h["via"] = "alias_stripped"
            if extra:
                allhits += extra
                break

    chosen, step, also, ambiguous = None, "none", [], None
    for ns in NS_ORDER:                                          # "已核实才自动认"的门：库里的命中都是已核实的
        keys = {h["key"] for h in allhits if h["ns"] == ns and h["verified"]}
        if ns == "skeleton" and len(keys) > 1:
            keys = _merge_rxnorm(allhits, keys)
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
        for key in ambiguous[1]:
            candidates.append({"kind": ambiguous[0], "ref": key, "name": "", "why_not_auto": "ambiguous"})
        ident = _identity("human", {"type": "human"}, "alias_exact", f"同一个库（{ambiguous[0]}）里对上不止一个药，转人工", norms[0] if norms else "", candidates)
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
        status = STATUS_AUTO_MATCHED
        return _out(ident, "public_db", status, chosen["anchor"].get("key", ""), 0.99 if step == "strong_id" else 0.95, log,
                    step_name="step1_strong_id" if step == "strong_id" else "step2_exact_alias")

    if pairs:                                                    # 登记库别名栏并排写的名字：取编号最小的当锚点
        group = sorted({oid, *pairs})
        canon = group[0]
        if canon != oid:
            ident = _identity("matched", {"type": "object", "object_id": canon, "key": "object:" + canon}, "alias_pair",
                              "登记库别名栏里并排写的名字", norms[0] if norms else "", candidates, {"tumor_class": "na", "form": "na"})
            return _out(ident, "registry", STATUS_AUTO_MATCHED, "object:" + canon, 0.9, log, step_name="step2_exact_alias")
        ident = _identity("new", {"type": "new"}, "alias_pair", "和别的药对象并排写在别名栏里，这个编号最小，当锚点", "", candidates)
        ident["paired_with"] = [p for p in group if p != oid]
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
