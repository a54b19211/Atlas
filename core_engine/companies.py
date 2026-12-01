"""公司成为对象（M66）：受理号申请人、监管名单申请人、上市名单、旧字典，归到同一家公司对象上。
不新建表、不迁移：对象表 kind=org，说法表只追加。

对象：中文公司 org:cn_name:<规范中文名>；英文公司沿用 org:registry_name:<规范英文名>。
说法（都只追加）：
  app.company_ref / reg.applicant_ref   受理号、监管名单指向的公司对象（旧说法不动）
  org.same_as          成员 → 主对象（主对象留中文；外国公司没中文名的留英文）。凭出处才写：listed（上市名单）、same_record（同一字段里一个中文一个英文）、uscc（信用代码相同）；人确认的 method=reviewed
  org.member_of        子公司 → 集团（不并）。来源：上市名单的子公司表、人判断
  org.same_as_candidate / org.member_of_candidate   待人核候选（status=待人核），写明来源（同药桥、同登记号、旧字典别名、模型提的、名字含集团名），一律不自动并
  org.uscc             上市名单里的统一社会信用代码（带出处）
M60 的"确认两家公司是同一家 / 不是 / 是子公司"见 judge_same_company；清单行见 pending_rows。
命令（经 scripts/atlas.sh run core_engine.companies）：build --dry-run | --apply，最后一行是 JSON。
"""
import json
import re
import unicodedata
from collections import Counter, defaultdict
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import text

from core_engine.objects import normalize_name

RULES_FILE = Path(__file__).resolve().parents[1] / "ontology" / "company_rules.json"
LISTED_FILE = Path(__file__).resolve().parents[1] / "ontology" / "listed_pharma.json"
SQL_TIMEOUT = "120s"
PENDING = "待人核"
CONFIRMED_SAME, CONFIRMED_SUB, CONFIRMED_DIFF, REVOKED = "已确认同一家", "已确认子公司", "确认不同", "已撤销"
KIND_SAME_COMPANY = "same_company"
MAX_CHAIN = 5
JUDGMENT_EXTRA: ContextVar[dict | None] = ContextVar("judgment_extra", default=None)  # 见 core_engine/submissions.py

CJK = re.compile(r"[一-鿿]")
KANA = re.compile(r"[぀-ヿ가-힯]")
LAT = re.compile(r"[A-Za-z]{2}")
USCC = re.compile(r"^[0-9A-Z]{18}$")
TOP_SEP = re.compile(r"[;/、]")
INNER_SEP = re.compile(r"\n|\s{2,}")


class CompanyError(Exception):
    """可以直接回给人看的错误；code 给程序分支用（形状同 M60 的 JudgmentError）。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def load_rules(path: Path = RULES_FILE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ── 切名和规范化（R1）─────────────────────────────────────────────────
def cn_id(name: str) -> str:
    return f"org:cn_name:{name}"


def en_id(name: str) -> str:
    return "org:registry_name:" + normalize_name(name, org=True)


def _clean_paren(s: str, rules: dict) -> str:
    """去掉括注里的生产说明（带冒号、带生产/压片等词）和日韩文括注；地名括注（百济神州（苏州））保留。"""
    def repl(m):
        inner = m.group(1)
        if re.search(r"[:：]", inner) or KANA.search(inner) or any(w in inner for w in rules["process_words"]):
            return ""
        return m.group(0)
    return re.sub(r"\(([^()]*)\)", repl, s)


def _cn_ok(s: str, rules: dict) -> bool:
    return bool(CJK.search(s)) and not LAT.search(s) and any(s.endswith(x) for x in rules["cn_company_suffixes"])


def _en_ok(s: str, rules: dict) -> bool:
    words = normalize_name(s).split()
    return bool(words) and not CJK.search(s) and (len(words) >= 2 or words[0] in rules["en_company_words"])


def joint_pair(piece: str, rules: dict) -> tuple[str, str] | None:
    """同一个字段里一个中文全称加一个英文全称（换行、两个空格、括号隔开）→ (中文, 英文)；认不准就返回 None。"""
    s = _clean_paren(unicodedata.normalize("NFKC", piece or "").strip(), rules)
    if not (CJK.search(s) and LAT.search(s)):
        return None
    m_lat, m_cjk = LAT.search(s), CJK.search(s)
    if m_cjk.start() < m_lat.start():
        cn, en = s[:m_lat.start()], s[m_lat.start():]
    else:
        en, cn = s[:m_cjk.start()], s[m_cjk.start():]
    cn = re.sub(r"\s+", "", cn).strip("()（）")
    en = re.sub(r"\s+", " ", en).strip().strip("()（）").strip()
    if cn.count("(") != cn.count(")"):
        cn = cn.strip("()")
    return (cn, en) if _cn_ok(cn, rules) and _en_ok(en, rules) else None


def split_names(raw: str, rules: dict) -> dict:
    """一个原始字串 → {"names": [{"name","lang"}], "joint": [(cn, en)], "skipped": [原因]}。
    ; / 、 切开不同的公司；每段先看是不是"中文＋英文"同串，不是就按换行/两个空格再切；医院高校协会不建。"""
    out = {"names": [], "joint": [], "skipped": []}
    s = unicodedata.normalize("NFKC", raw or "")
    s = _clean_paren(s, rules)   # 生产说明括注里常有顿号，要在切分之前去掉
    for piece in TOP_SEP.split(s):
        piece = piece.strip()
        if len(piece) < 2:
            continue
        j = joint_pair(piece, rules)
        if j:
            out["joint"].append(j)
            out["names"] += [{"name": j[0], "lang": "cn"}, {"name": j[1], "lang": "en"}]
            continue
        for part in INNER_SEP.split(_clean_paren(piece, rules)):
            part = part.strip()
            if len(part) < 2:
                continue
            if CJK.search(part) and LAT.search(part):
                out["skipped"].append("mixed_unparsed")
            elif CJK.search(part):
                part = re.sub(r"\s+", "", part)
                if any(w in part for w in rules["non_company_words"]):
                    out["skipped"].append("non_company")
                elif len(part) >= 3:
                    out["names"].append({"name": part, "lang": "cn"})
            elif LAT.search(part) and normalize_name(part, org=True):
                out["names"].append({"name": re.sub(r"\s+", " ", part).strip(), "lang": "en"})
    return out


def _oid(n: dict) -> str:
    return cn_id(n["name"]) if n["lang"] == "cn" else en_id(n["name"])


def _obj(oid: str, name: str) -> dict:
    scheme = "cn_name" if oid.startswith("org:cn_name:") else "registry_name"
    return {"object_id": oid, "kind": "org", "id_scheme": scheme, "id_value": oid.split(":", 2)[2], "name": name}


# ── 读现状 ────────────────────────────────────────────────────────────
def _latest_rows(conn, predicate: str) -> list:
    return conn.execute(text("SELECT DISTINCT ON (subject_id) subject_id, value, version_id, claim_id FROM atlas_claims "
                             "WHERE predicate = :p ORDER BY subject_id, claim_id DESC"), {"p": predicate}).all()


def load_listed(path: Path = LISTED_FILE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def load_dict_aliases(conn) -> dict[int, list[tuple[str, str]]]:
    """旧字典里公司的别名，只取 dict_id、name、lang 三列（M32 的规矩）。"""
    rows = conn.execute(text("SELECT a.dict_id, a.name, a.lang FROM entity_aliases a JOIN entity_dict d ON d.id = a.dict_id "
                             "WHERE d.entity_type = 'Company' AND NOT d.is_deleted AND NOT a.is_deleted")).all()
    out = defaultdict(list)
    for dict_id, name, lang in rows:
        out[dict_id].append((name, lang or ""))
    return out


# ── 计划（只读，不写库）────────────────────────────────────────────────
def build_plan(conn, rules: dict | None = None, listed: dict | None = None, extra: dict | None = None,
               dict_aliases: dict | None = None, model_pairs: list | None = None) -> dict:
    """extra: {"names": [原始字串], "ctr_pairs": [{"nct","ctr","sponsor","applicant"}]}（fabric 侧导出，一次性导出，脚本已删）。
    返回 plan：objects、refs（受理号/监管名单 → 公司对象）、same_as、member_of、uscc、candidates、报数。"""
    rules, listed = rules or load_rules(), listed or load_listed()
    extra = extra or {}
    objects: dict[str, str] = {}
    name_votes: dict[str, Counter] = defaultdict(Counter)

    def add(n: dict) -> str:
        oid = _oid(n)
        name_votes[oid][n["name"]] += 1
        return oid

    refs, joint = {"application": {}, "regulatory": {}}, defaultdict(list)
    skipped = Counter()
    sources = Counter()
    for subject, value, version_id, _ in _latest_rows(conn, "app.companies"):
        ids = []
        for raw in value or []:
            r = split_names(str(raw), rules)
            skipped.update(r["skipped"])
            ids += [add(n) for n in r["names"]]
            for cn, en in r["joint"]:
                joint[(cn_id(cn), en_id(en))].append({"subject": subject, "version_id": version_id})
        refs["application"][subject] = (list(dict.fromkeys(ids)), version_id)
        sources["app.companies"] += len(value or [])
    for subject, value, version_id, _ in _latest_rows(conn, "reg.applicant"):
        r = split_names(str(value or ""), rules)
        skipped.update(r["skipped"])
        ids = [add(n) for n in r["names"]]
        for cn, en in r["joint"]:
            joint[(cn_id(cn), en_id(en))].append({"subject": subject, "version_id": version_id})
        refs["regulatory"][subject] = (list(dict.fromkeys(ids)), version_id)
    for raw in extra.get("names", []):
        r = split_names(str(raw), rules)
        skipped.update(r["skipped"])
        for n in r["names"]:
            add(n)
        for cn, en in r["joint"]:
            joint[(cn_id(cn), en_id(en))].append({"subject": None, "version_id": None})

    # 上市名单：名字、别名、英文全称、子公司、信用代码（出处是名单版本和该行 source_note 里的年报页码）
    same_as: dict[str, dict] = {}       # 成员 oid → {anchor, evidence_kind, evidence_ref, quote}
    conflicts: list[dict] = []
    member_of: dict[str, dict] = {}
    uscc: dict[str, dict] = {}
    groups = defaultdict(list)
    for row in listed["orgs"]:
        c = re.sub(r"\s+", "", unicodedata.normalize("NFKC", row.get("name_cn") or ""))
        if c:
            groups[c].append(row)
    cores: dict[str, list[str]] = {}
    for c, rows in groups.items():
        main = cn_id(c)
        add({"name": c, "lang": "cn"})
        ref0 = {"list_version": listed.get("version"), "code": rows[0].get("code"), "exchange": rows[0].get("exchange")}
        quote = (rows[0].get("source_note") or "")[:300]
        members: list[tuple[dict, dict]] = []
        for row in rows:
            ref = {"list_version": listed.get("version"), "code": row.get("code"), "exchange": row.get("exchange")}
            for a in [row.get("name_en")] + list(row.get("aliases") or []):
                a = (a or "").strip()
                if a:
                    members.append(({"name": re.sub(r"\s+", "", unicodedata.normalize("NFKC", a)) if CJK.search(a) else a,
                                     "lang": "cn" if CJK.search(a) else "en"}, ref))
            for sub in row.get("subsidiaries") or []:
                sc = re.sub(r"\s+", "", unicodedata.normalize("NFKC", sub.get("name_cn") or ""))
                if sc:
                    sid = add({"name": sc, "lang": "cn"})
                    member_of.setdefault(sid, {"group": main, "evidence_kind": "listed_subsidiary", "evidence_ref": ref, "quote": quote})
                    if (sub.get("name_en") or "").strip():
                        e = add({"name": sub["name_en"].strip(), "lang": "en"})
                        same_as.setdefault(e, {"anchor": sid, "evidence_kind": "listed", "evidence_ref": ref, "quote": quote})
            u = (row.get("uscc") or "").strip().upper()
            if USCC.match(u):
                uscc.setdefault(u, {"mains": []})["mains"].append(main)
                uscc[u].update(ref=ref, quote=quote)
        for n, ref in members:
            mid = add(n)
            if mid == main:
                continue
            if mid in same_as and same_as[mid]["anchor"] != main:
                conflicts.append({"object": mid, "a": same_as[mid]["anchor"], "b": main, "why": "名单里两家都写了这个名字"})
                continue
            same_as.setdefault(mid, {"anchor": main, "evidence_kind": "listed", "evidence_ref": ref, "quote": quote})
        core_words = {w for w in [re.sub(r"(股份)?有限(责任)?公司$|股份公司$|[(（]集团[)）]|集团$", "", c)] if len(w) >= rules["min_core_len"]}
        core_words |= {a for a in (x for r in rows for x in (r.get("aliases") or [])) if CJK.search(a) and len(a) >= rules["min_core_len"]}
        cores[main] = sorted(core_words)
    for u, d in uscc.items():
        mains = sorted(set(d["mains"]))
        for m in mains[1:]:
            same_as.setdefault(m, {"anchor": mains[0], "evidence_kind": "uscc", "evidence_ref": {**d["ref"], "uscc": u}, "quote": d["quote"]})

    # 路 2：同一个字段里一个中文一个英文
    en_for_cn = defaultdict(set)
    cn_for_en = defaultdict(set)
    for (c, e), _ in joint.items():
        en_for_cn[c].add(e)
        cn_for_en[e].add(c)
    joint_merged = joint_ambiguous = 0
    for (c, e), hits in sorted(joint.items()):
        if e in same_as or c == e:
            continue
        if len(cn_for_en[e]) > 1 or len(en_for_cn[c]) > 1:
            joint_ambiguous += 1
            continue
        same_as[e] = {"anchor": c, "evidence_kind": "same_record", "evidence_ref": hits[0], "quote": f"同一字段中英文并写（共 {len(hits)} 处）"}
        joint_merged += 1

    def root(o: str) -> str:
        seen = [o]
        while o in same_as and same_as[o]["anchor"] not in seen and len(seen) <= MAX_CHAIN:
            o = same_as[o]["anchor"]
            seen.append(o)
        return o

    # 母子不并：member_of 两端若被并到同一个根，删掉那条 same_as（保守，留 member_of）
    for child, m in member_of.items():
        if root(child) == root(m["group"]) and child in same_as:
            conflicts.append({"object": child, "a": same_as[child]["anchor"], "b": m["group"], "why": "子公司被并到母公司，已拒绝"})
            del same_as[child]
    oids = set(name_votes) | set(same_as) | set(member_of) | {x["anchor"] for x in same_as.values()} | {m["group"] for m in member_of.values()}
    for oid in oids:
        objects[oid] = name_votes[oid].most_common(1)[0][0] if name_votes.get(oid) else oid.split(":", 2)[2]

    # 候选
    ref_counts = Counter(o for ids, _ in refs["application"].values() for o in ids)
    cands: dict[tuple, dict] = {}

    def candidate(a: str, b: str, source: str, score: float, evidence: str, relation: str = "same"):
        if a == b or root(a) == root(b):
            return
        for o in (a, b):
            objects.setdefault(o, o.split(":", 2)[2])
        subj, other = (a, b) if a.startswith("org:cn_name:") or not b.startswith("org:cn_name:") else (b, a)
        key = (relation, *sorted((subj, other)))
        prev = cands.get(key)
        item = {"subject": subj, "other": other, "source": source, "score": score, "evidence": evidence[:400], "relation": relation}
        if prev is None or rules["candidate_sources"][source]["rank"] < rules["candidate_sources"][prev["source"]]["rank"]:
            cands[key] = item

    # ① 同药桥
    app_cn = defaultdict(set)
    app_by_drug = defaultdict(set)
    for subject, drug in conn.execute(text("SELECT DISTINCT subject_id, value->>'object_id' FROM atlas_claims "
                                           "WHERE predicate = 'app.drug' AND value ->> 'object_id' IS NOT NULL")).all():
        app_by_drug[drug].add(subject)
    trial_by_drug = defaultdict(set)
    sponsor_of = {s: (v or {}).get("object_id") for s, v, _, _ in _latest_rows(conn, "trial.sponsor")}
    for subject, value, _, _ in _latest_rows(conn, "trial.test_drugs"):
        for d in (value or {}).get("drugs", []):
            if d.get("object_id") and sponsor_of.get(subject):
                trial_by_drug[d["object_id"]].add(subject)
    bridge = defaultdict(set)
    for drug, apps in app_by_drug.items():
        ens = {sponsor_of[t] for t in trial_by_drug.get(drug, ())}
        cns = {o for a in apps for o in refs["application"].get(a, ([], None))[0] if o.startswith("org:cn_name:")}
        for c in cns:
            for e in ens:
                if e and e.startswith("org:registry_name:"):
                    bridge[(c, e)].add(drug.split(":", 2)[2])
    for (c, e), drugs in sorted(bridge.items()):
        candidate(c, e, "same_drug_bridge", len(drugs), "同一个研发代号的药：" + "、".join(sorted(drugs)[:5]) + "；受理号上写中文公司，试验上写英文申办方")
    # ② 同登记号（fabric 里中文申请人和英文申办方挂在同一个登记号上）
    for p in extra.get("ctr_pairs", []):
        cns = [x for x in split_names(p.get("applicant") or "", rules)["names"] if x["lang"] == "cn"]
        if p.get("sponsor") and cns:
            e = en_id(p["sponsor"])
            if e != "org:registry_name:":
                for n in cns:
                    candidate(cn_id(n["name"]), e, "same_registration_no", round(1 / len(cns), 2),
                              f"同一个登记号 {p.get('ctr')}（试验 {p.get('nct')}）：申请人写 {n['name']}，申办方写 {p['sponsor']}；申请人和申办方常是母子公司")
    # ③ 旧字典别名
    cn_set = {o for o in objects if o.startswith("org:cn_name:")}
    en_set = {o for o in objects if o.startswith("org:registry_name:")}
    for dict_id, als in (dict_aliases or {}).items():
        cs = {cn_id(re.sub(r"\s+", "", n)) for n, _ in als if CJK.search(n) and not LAT.search(n)} & cn_set
        es = {en_id(n) for n, _ in als if not CJK.search(n) and normalize_name(n, org=True)} & en_set
        for c in cs:
            for e in es:
                candidate(c, e, "old_dict_alias", 1, f"旧字典第 {dict_id} 条同时有这两个名字（字典里的中英对照没人核过）")
    # ④ 模型提的（只收文件里给的，不在这里调模型）
    model_unmatched = 0
    for m in model_pairs or []:
        c, e = cn_id(re.sub(r"\s+", "", m.get("cn", ""))), en_id(m.get("en", ""))
        if c in cn_set and e in objects:
            candidate(c, e, "model_proposal", float(m.get("score", 0.5)), "模型提：" + (m.get("reason") or ""))
        else:
            model_unmatched += 1
    # ⑤ 名字含集团名 → 疑似子公司（不是同一家）
    for main, words in cores.items():
        for o in sorted(cn_set):
            if o != main and root(o) != root(main) and member_of.get(o, {}).get("group") != main and any(w in o.split(":", 2)[2] for w in words):
                candidate(o, main, "name_contains", ref_counts[o],
                          f"名字里含集团名“{[w for w in words if w in o.split(':', 2)[2]][0]}”，可能是子公司，要年报或公告当出处", "subsidiary")

    apps_total = conn.execute(text("SELECT count(*) FROM atlas_objects WHERE kind = 'application'")).scalar() or 0
    with_ref = sum(1 for ids, _ in refs["application"].values() if ids)
    report = {"rules_version": rules["version"], "listed_version": listed.get("version"),
              "objects": {"cn": sum(o.startswith("org:cn_name:") for o in objects), "en": sum(o.startswith("org:registry_name:") for o in objects)},
              "skipped": dict(skipped),
              "same_as": dict(Counter(v["evidence_kind"] for v in same_as.values())),
              "same_as_blocked": {"conflicts": len(conflicts), "joint_ambiguous": joint_ambiguous},
              "member_of": len(member_of), "uscc": len(uscc),
              "candidates": dict(Counter(c["source"] for c in cands.values())), "model_unmatched": model_unmatched,
              "applications": {"total": apps_total, "with_company": with_ref,
                               "share": round(with_ref / apps_total, 4) if apps_total else None},
              "regulatory_with_company": sum(1 for ids, _ in refs["regulatory"].values() if ids)}
    return {"objects": objects, "refs": refs, "same_as": same_as, "member_of": member_of, "uscc": uscc, "candidates": list(cands.values()),
            "conflicts": conflicts, "root": root, "ref_counts": ref_counts, "report": report}


# ── 写库（只追加，可重跑）──────────────────────────────────────────────
def _insert_many(conn, rows: list[dict]):
    for i in range(0, len(rows), 5000):
        conn.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method, version_id, quote) "
                          "VALUES (:subject_id, :predicate, CAST(:value AS jsonb), :method, :version_id, :quote)"),
                     [{**r, "value": json.dumps(r["value"], ensure_ascii=False), "version_id": r.get("version_id"),
                       "quote": (r.get("quote") or "")[:300]} for r in rows[i:i + 5000]])


def apply_plan(conn, plan: dict, rules: dict) -> dict:
    conn.execute(text(f"SET LOCAL statement_timeout = '{SQL_TIMEOUT}'"))
    objs = [_obj(o, n) for o, n in plan["objects"].items()]
    for i in range(0, len(objs), 5000):
        conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) VALUES (:object_id, :kind, :id_scheme, :id_value, :name) "
                          "ON CONFLICT (object_id) DO NOTHING"), objs[i:i + 5000])
    latest = {}
    for pred in ("app.company_ref", "reg.applicant_ref", "org.same_as", "org.member_of", "org.uscc"):
        latest[pred] = {s: (v, m) for s, v, m in conn.execute(text(
            "SELECT DISTINCT ON (subject_id) subject_id, value, method FROM atlas_claims WHERE predicate = :p ORDER BY subject_id, claim_id DESC"), {"p": pred})}
    cand_latest = {}
    for pred in ("org.same_as_candidate", "org.member_of_candidate"):
        for s, v in conn.execute(text("SELECT DISTINCT ON (subject_id, value->>'object_id') subject_id, value FROM atlas_claims "
                                      "WHERE predicate = :p ORDER BY subject_id, value->>'object_id', claim_id DESC"), {"p": pred}):
            cand_latest[(pred, s, v.get("object_id"))] = v
    rows, skipped_human = [], 0
    for kind, pred in (("application", "app.company_ref"), ("regulatory", "reg.applicant_ref")):
        for subject, (ids, vid) in plan["refs"][kind].items():
            if ids and (latest[pred].get(subject) or (None,))[0] != {"orgs": ids}:
                rows.append({"subject_id": subject, "predicate": pred, "value": {"orgs": ids}, "method": "registry", "version_id": vid,
                             "quote": "；".join(objects_name(plan, o) for o in ids)})
    for member, d in sorted(plan["same_as"].items()):
        cur = latest["org.same_as"].get(member)
        value = {"anchor": {"type": "object", "object_id": d["anchor"]}, "status": "matched", "evidence_kind": d["evidence_kind"],
                 "evidence_ref": d["evidence_ref"]}
        if cur and (cur[1] == "reviewed" or cur[0].get("anchor") == value["anchor"]):
            skipped_human += cur[1] == "reviewed"
            continue
        rows.append({"subject_id": member, "predicate": "org.same_as", "value": value, "method": "registry", "quote": d["quote"]})
    for child, d in sorted(plan["member_of"].items()):
        value = {"group": {"object_id": d["group"]}, "status": "matched", "evidence_kind": d["evidence_kind"], "evidence_ref": d["evidence_ref"]}
        cur = latest["org.member_of"].get(child)
        if not cur or (cur[1] != "reviewed" and cur[0].get("group") != value["group"]):
            rows.append({"subject_id": child, "predicate": "org.member_of", "value": value, "method": "registry", "quote": d["quote"]})
    for u, d in sorted(plan["uscc"].items()):
        for main in sorted(set(d["mains"])):
            value = {"uscc": u, "evidence_ref": d["ref"]}
            if (latest["org.uscc"].get(main) or (None,))[0] != value:
                rows.append({"subject_id": main, "predicate": "org.uscc", "value": value, "method": "registry", "quote": d["quote"]})
    cand_new = cand_kept = 0
    for c in plan["candidates"]:
        pred = "org.member_of_candidate" if c["relation"] == "subsidiary" else "org.same_as_candidate"
        value = {"object_id": c["other"], "status": PENDING, "source": c["source"], "source_label": rules["candidate_sources"][c["source"]]["label"],
                 "score": c["score"], "evidence": c["evidence"], "relation": c["relation"]}
        seen = [cand_latest.get((pred, c["subject"], c["other"])), cand_latest.get((pred, c["other"], c["subject"]))]
        if any(s and s.get("status") != PENDING for s in seen):   # 人已经判过（确认/不同/撤销）：不再提
            cand_kept += 1
            continue
        if any(s and all(s.get(k) == value[k] for k in ("source", "score", "evidence")) for s in seen):
            continue
        rows.append({"subject_id": c["subject"], "predicate": pred, "value": value, "method": "model" if c["source"] == "model_proposal" else "registry",
                     "quote": c["evidence"]})
        cand_new += 1
    _insert_many(conn, rows)
    return {"objects_offered": len(objs), "claims_appended": len(rows), "by_predicate": dict(Counter(r["predicate"] for r in rows)),
            "candidates_new": cand_new, "candidates_left_alone_because_judged": cand_kept, "same_as_left_alone_reviewed": skipped_human}


def objects_name(plan: dict, oid: str) -> str:
    return plan["objects"].get(oid, oid)


# ── 读侧：主对象 ──────────────────────────────────────────────────────
def main_map(conn) -> dict[str, str]:
    """成员 → 最终主对象（最新一条 org.same_as 是 matched 才算；最多顺 5 步；有环就停）。"""
    direct = {}
    for s, v in conn.execute(text("SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE predicate = 'org.same_as' "
                                  "ORDER BY subject_id, claim_id DESC")):
        a = (v or {}).get("anchor") or {}
        if v.get("status") == "matched" and a.get("object_id"):
            direct[s] = a["object_id"]
    out = {}
    for s in direct:
        seen = [s]
        while seen[-1] in direct and direct[seen[-1]] not in seen and len(seen) <= MAX_CHAIN:
            seen.append(direct[seen[-1]])
        out[s] = seen[-1]
    return out


def members_of(conn, main: str) -> dict:
    """主对象名下：同一家的全部成员，和属于它的子公司（汇总时写明是汇总）。"""
    mm = main_map(conn)
    same = sorted(m for m, root in mm.items() if root == main)
    subs = sorted(s for s, v in conn.execute(text(
        "SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE predicate = 'org.member_of' ORDER BY subject_id, claim_id DESC"))
        if v.get("status") == "matched" and mm.get((v.get("group") or {}).get("object_id"), (v.get("group") or {}).get("object_id")) == main)
    return {"main": main, "same": same, "subsidiaries": subs}


# ── M60：确认两家公司是同一家 / 不是 / 是子公司 ───────────────────────────
def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _insert(conn, subject: str, predicate: str, value: dict, quote: str = "", method: str = "reviewed") -> int:
    if predicate == "human.judgment" and JUDGMENT_EXTRA.get():  # 学生提交、老师通过：留痕里多记 submitted_by、submission_id
        value = {**value, **JUDGMENT_EXTRA.get()}
    return conn.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method, version_id, quote) "
                             "VALUES (:s, :p, CAST(:v AS jsonb), :m, NULL, :q) RETURNING claim_id"),
                        {"s": subject, "p": predicate, "v": json.dumps(value, ensure_ascii=False), "m": method, "q": (quote or "")[:300]}).scalar_one()


def _latest(conn, subject: str, predicate: str) -> dict | None:
    r = conn.execute(text("SELECT claim_id, value, method FROM atlas_claims WHERE subject_id=:s AND predicate=:p ORDER BY claim_id DESC LIMIT 1"),
                     {"s": subject, "p": predicate}).mappings().first()
    return dict(r) if r else None


def _latest_cand(conn, pred: str, subject: str, other: str) -> dict | None:
    r = conn.execute(text("SELECT claim_id, value, method FROM atlas_claims WHERE subject_id=:s AND predicate=:p AND value->>'object_id' = :o "
                          "ORDER BY claim_id DESC LIMIT 1"), {"s": subject, "p": pred, "o": other}).mappings().first()
    return dict(r) if r else None


def _org(conn, oid: str) -> dict:
    r = conn.execute(text("SELECT object_id, kind, id_scheme, id_value, name FROM atlas_objects WHERE object_id=:o"), {"o": oid}).mappings().first()
    if not r or r["kind"] != "org":
        raise CompanyError("no_such_object", "没有这个公司对象")
    return dict(r)


def _final(conn, oid: str) -> str:
    seen = [oid]
    for _ in range(MAX_CHAIN):
        row = _latest(conn, seen[-1], "org.same_as")
        v = (row or {}).get("value") or {}
        a = v.get("anchor") or {}
        if v.get("status") == "matched" and a.get("object_id") and a["object_id"] not in seen:
            seen.append(a["object_id"])
        else:
            break
    return seen[-1]


def impact(conn, ids: list[str]) -> dict[str, dict]:
    """每个公司对象名下的试验数（trial.sponsor 最新一条）和受理号数（app.company_ref），一次批量算。"""
    out = {i: {"trials": 0, "applications": 0, "ncts": []} for i in ids}
    for o, ncts in conn.execute(text(
            "SELECT t.org, array_agg(t.nct ORDER BY t.nct) FROM (SELECT value->>'object_id' AS org, split_part(subject_id, ':', 3) AS nct FROM ("
            " SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE predicate = 'trial.sponsor' ORDER BY subject_id, claim_id DESC) s) t "
            "WHERE t.org = ANY(:o) GROUP BY t.org"), {"o": ids}):
        out[o].update(trials=len(ncts), ncts=ncts[:200])
    for o, n in conn.execute(text(
            "SELECT o, count(*) FROM (SELECT jsonb_array_elements_text(value->'orgs') AS o FROM (SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims "
            "WHERE predicate = 'app.company_ref' ORDER BY subject_id, claim_id DESC) r) x WHERE o = ANY(:o) GROUP BY o"), {"o": ids}):
        out[o]["applications"] = n
    return out


def judge_same_company(conn, *, org_a: str, org_b: str, verdict: str, keep: str | None = None, parent: str | None = None,
                       note: str, by: str, expect_claim_id: int | None = None, **_) -> dict:
    """verdict: same（并成一家，keep 是主对象，默认中文那个）| different（不是同一家）| subsidiary（parent 是集团，另一个是子公司）。
    留痕说法 human.judgment（kind=same_company）加效力说法，来路都是 reviewed，旧的不改不删；形状同 M60 的 judge_same_drug。"""
    note = (note or "").strip()
    if not note:
        raise CompanyError("note_required", "备注必填：写一句为什么这样判")
    if not (by or "").strip():
        raise CompanyError("by_required", "没有操作人")
    if verdict not in ("same", "different", "subsidiary"):
        raise CompanyError("bad_verdict", "verdict 只能是 same、different 或 subsidiary")
    if org_a == org_b:
        raise CompanyError("same_object", "两个编号是同一个对象")
    a, b = _org(conn, org_a), _org(conn, org_b)
    restore, target, effects, judged = [], {"verdict": verdict, "pair": [org_a, org_b]}, {}, org_a
    for pred in ("org.same_as_candidate", "org.member_of_candidate"):
        for s, o in ((org_a, org_b), (org_b, org_a)):
            p = _latest_cand(conn, pred, s, o)
            if p:
                restore.append({"subject": s, "predicate": pred, "other": o, "value": p["value"], "method": p["method"]})
    if verdict == "same":
        keep = keep or (org_a if (a["id_scheme"] == "cn_name" or b["id_scheme"] != "cn_name") else org_b)
        if keep not in (org_a, org_b):
            raise CompanyError("bad_keep", "keep 要是这两家之一")
        loser = org_b if keep == org_a else org_a
        main = _final(conn, keep)
        if main == _final(conn, loser):
            raise CompanyError("already", "已经并在一起了")
        if main == loser:
            raise CompanyError("cycle", "留下的那个已经并到另一个上了，会绕成圈；请反过来选")
        loser = _final(conn, loser)  # 被并的若已并到别的主对象上，挪的是它的主对象，原来的并法不动、不断链
        mem = {s: v for s, v in conn.execute(text("SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE predicate='org.member_of' "
                                                  "ORDER BY subject_id, claim_id DESC"))}
        for x, y in ((loser, main), (main, loser)):
            if ((mem.get(x) or {}).get("group") or {}).get("object_id") == y:
                raise CompanyError("parent_child", "这两家是母子公司，不能并成一家")
        prev = _latest(conn, loser, "org.same_as")
        if expect_claim_id is not None and (prev["claim_id"] if prev else None) != expect_claim_id:
            raise CompanyError("changed", "这家公司刚被别人改过，请刷新再看")
        if prev and prev["method"] == "reviewed" and ((prev["value"].get("anchor") or {}).get("object_id") == main):
            raise CompanyError("already", "已经确认过并在一起了")
        judged = loser
        restore.append({"subject": loser, "predicate": "org.same_as", "other": None, "value": (prev or {}).get("value"),
                        "method": (prev or {}).get("method") or "registry"})
        effects = {"merged_from": loser, "merged_into": main, **{k: v for k, v in impact(conn, [loser])[loser].items() if k != "ncts"}}
        target["keep"] = keep
    elif verdict == "subsidiary":
        if parent not in (org_a, org_b):
            raise CompanyError("bad_parent", "parent 要是这两家之一")
        child = org_b if parent == org_a else org_a
        if _final(conn, child) == _final(conn, parent):
            raise CompanyError("same_group", "这两家已经并成一家了，不能再当母子")
        prev = _latest(conn, child, "org.member_of")
        judged = child
        restore.append({"subject": child, "predicate": "org.member_of", "other": None, "value": (prev or {}).get("value"),
                        "method": (prev or {}).get("method") or "registry"})
        effects = {"child": child, "parent": parent}
        target["parent"] = parent
    jv = {"kind": KIND_SAME_COMPANY, "action": "deny" if verdict == "different" else "confirm", "by": by, "at": _now(), "note": note,
          "object": judged, "other": org_b if judged == org_a else org_a, "target": target, "restore": restore, "effects": effects}
    jid = _insert(conn, judged, "human.judgment", jv, note)
    status = {"same": CONFIRMED_SAME, "subsidiary": CONFIRMED_SUB, "different": CONFIRMED_DIFF}[verdict]
    if verdict == "same":
        _insert(conn, judged, "org.same_as", {"anchor": {"type": "object", "object_id": effects["merged_into"]}, "status": "matched",
                                              "evidence_kind": "reviewed", "evidence_ref": {"judgment_id": jid, "by": by}, "judgment_id": jid}, note)
    elif verdict == "subsidiary":
        _insert(conn, judged, "org.member_of", {"group": {"object_id": parent}, "status": "matched", "evidence_kind": "reviewed",
                                                "evidence_ref": {"judgment_id": jid, "by": by}, "judgment_id": jid}, note)
    pred = "org.member_of_candidate" if verdict == "subsidiary" else "org.same_as_candidate"
    for s, o in ((org_a, org_b), (org_b, org_a)):   # 清单只列"最新状态仍是待人核"的对，写一条新状态它就消失
        _insert(conn, s, pred, {"object_id": o, "status": status, "evidence": note, "by": by, "at": jv["at"], "judgment_id": jid}, note)
    imp = impact(conn, [judged])[judged]
    return {"judgment_id": jid, "merged": {"from": effects["merged_from"], "into": effects["merged_into"]} if verdict == "same" else None,
            "member_of": {"child": judged, "parent": parent} if verdict == "subsidiary" else None,
            "affected": {"trials_n": imp["trials"], "applications_n": imp["applications"], "scope": "org", "object_id": judged,
                         "trials": imp["ncts"][:500]}}


def effect_is_latest(conn, j: dict, jid: int) -> bool:
    """给 M60 的 revoke 用：这条公司判断的效力说法现在还是最新一条才许撤。"""
    checks = []
    if j["target"]["verdict"] == "same":
        checks.append((j["object"], "org.same_as"))
    elif j["target"]["verdict"] == "subsidiary":
        checks.append((j["object"], "org.member_of"))
    for subj, pred in checks:
        row = _latest(conn, subj, pred)
        if not row or (row["value"] or {}).get("judgment_id") != jid:
            return False
    pred = "org.member_of_candidate" if j["target"]["verdict"] == "subsidiary" else "org.same_as_candidate"
    a, b = j["target"]["pair"]
    return all(((_latest_cand(conn, pred, s, o) or {}).get("value") or {}).get("judgment_id") == jid for s, o in ((a, b), (b, a)))


def restore_same_company(conn, j: dict, rid: int, note: str) -> list[dict]:
    """给 M60 的 revoke 用：把判断前的样子原样再追加一遍（旧说法不删）。没有判断前的值就写"已撤销"。"""
    out = []
    for r in j["restore"]:
        if r["predicate"] in ("org.same_as", "org.member_of"):
            v = r["value"] or {"status": "revoked", "reason": "人工判断已撤销"}
        else:
            v = r["value"] or {"object_id": r["other"], "status": REVOKED}
        _insert(conn, r["subject"], r["predicate"], {**v, "restored_by": rid}, note, method=r["method"])
        out.append({"predicate": r["predicate"], "subject": r["subject"]})
    return out


def pending_rows(conn, limit: int | None = None) -> dict:
    """给 M60 清单用的行（kind=same_company），形状同 same_drug 行，另加 source、relation、score。
    取每一对（两个方向合起来）最新一条，状态仍是待人核的；同药桥排最前，再按影响（试验数加受理号数）、分数、名字稳定排。"""
    rules = load_rules()
    latest = {}
    for pred in ("org.same_as_candidate", "org.member_of_candidate"):
        for cid, s, v in conn.execute(text("SELECT claim_id, subject_id, value FROM atlas_claims WHERE predicate = :p"), {"p": pred}):
            key = (pred, *sorted((s, v.get("object_id"))))
            if key not in latest or latest[key][0] < cid:
                latest[key] = (cid, s, v)
    live = [(k, s, v) for k, (cid, s, v) in latest.items() if v.get("status") == PENDING]
    ids = sorted({x for _, s, v in live for x in (s, v["object_id"])})
    names = {r[0]: r[1] for r in conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:o)"), {"o": ids})}
    imp = impact(conn, ids) if ids else {}
    rows = []
    for k, s, v in live:
        o = v["object_id"]
        i1, i2 = imp.get(s, {}), imp.get(o, {})
        ncts = sorted(set(i1.get("ncts", [])) | set(i2.get("ncts", [])))
        rows.append({"kind": KIND_SAME_COMPANY, "object": {"id": s, "name": names.get(s, s)}, "other": {"id": o, "name": names.get(o, o)},
                     "reason": f"[{v.get('source_label', '')}] {v.get('evidence', '')}", "trials": len(ncts), "ncts": ncts[:200],
                     "applications": i1.get("applications", 0) + i2.get("applications", 0), "source": v.get("source"),
                     "relation": v.get("relation", "same"), "score": v.get("score", 0)})
    rank = lambda r: rules["candidate_sources"].get(r["source"], {"rank": 9})["rank"]  # noqa: E731
    rows.sort(key=lambda r: (rank(r), -(r["trials"] + r["applications"]), -float(r["score"] or 0), r["object"]["name"] or "", r["object"]["id"]))
    counts = dict(Counter(r["source"] for r in rows))
    return {"count": len(rows), "by_source": counts, "rows": rows[:limit] if limit else rows}


# ── 命令 ──────────────────────────────────────────────────────────────
def _snapshot(conn, plan: dict, patterns: dict[str, str]) -> dict:
    """验收三家现状：每家在计划里的主对象、成员、受理号数、候选来源。只读计划，不写库。"""
    out = {}
    for label, pat in patterns.items():
        mains = [o for o in plan["objects"] if o.startswith("org:cn_name:") and re.search(pat, o) and o not in plan["same_as"]]
        refs = plan["ref_counts"]
        rank_ = sorted(mains, key=lambda o: -refs[o])[:4]
        info = []
        for m in rank_:
            mem = sorted(x for x in plan["same_as"] if plan["root"](x) == m)
            subs = sorted(c for c, d in plan["member_of"].items() if d["group"] == m)
            cs = [(c["source"], c["other"] if c["subject"] == m else c["subject"]) for c in plan["candidates"] if m in (c["subject"], c["other"])]
            info.append({"main": m, "applications": refs[m], "same_as_members": [(x, plan["same_as"][x]["evidence_kind"]) for x in mem],
                         "subsidiaries_listed": subs, "candidates": cs[:8]})
        out[label] = info
    return out


def main(argv=None) -> int:
    import argparse

    from db.session import get_engine

    p = argparse.ArgumentParser(prog="python -m core_engine.companies")
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="建公司对象、挂指向、写出处并上的说法、写候选（候选一律待人核）")
    g = b.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true", help="只算，报会建多少对象、多少 same_as、多少候选（按来源分）")
    g.add_argument("--apply", action="store_true", help="真写（只追加，可重跑）")
    b.add_argument("--extra-file", help="fabric 侧一次性导出的 JSON（目录集持有人、登记平台申请人、同登记号对子）")
    b.add_argument("--model-file", help="模型提的候选 JSON：[{cn, en, reason, score}]（不在这里调模型）")
    b.add_argument("--no-dict", action="store_true", help="不读旧字典")
    b.add_argument("--snapshot", action="store_true", help="dry-run 时附上恒瑞、宜联、百济三家的现状")
    sub.add_parser("pending", help="打印等人核的公司候选（M60 清单的行）").add_argument("--limit", type=int, default=20)
    args = p.parse_args(argv)
    engine = get_engine()
    if args.command == "pending":
        with engine.connect() as conn:
            conn.execute(text("SET LOCAL statement_timeout = '60s'"))
            print(json.dumps(pending_rows(conn, args.limit), ensure_ascii=False))
        return 0
    rules = load_rules()
    extra = json.loads(Path(args.extra_file).read_text(encoding="utf-8")) if args.extra_file else None
    model = json.loads(Path(args.model_file).read_text(encoding="utf-8")) if args.model_file else None
    with engine.connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text("SET LOCAL statement_timeout = '120s'"))
        dict_aliases = None if args.no_dict else load_dict_aliases(conn)
        plan = build_plan(conn, rules, extra=extra, dict_aliases=dict_aliases, model_pairs=model)
        snap = _snapshot(conn, plan, {"恒瑞": "恒瑞", "宜联": "宜联", "百济": "百济神州"}) if args.snapshot else None
    result = {"mode": "dry-run" if args.dry_run else "apply", "report": plan["report"], "conflicts": plan["conflicts"][:20]}
    if snap:
        result["snapshot"] = snap
    if args.apply:
        with engine.begin() as conn:
            result["applied"] = apply_plan(conn, plan, rules)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
