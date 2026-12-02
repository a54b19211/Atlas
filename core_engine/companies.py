"""公司成为对象（M66）：受理号申请人、监管名单申请人、上市名单、旧字典，归到同一家公司对象上。
不新建表、不迁移：对象表 kind=org，说法表只追加。

对象：中文公司 org:cn_name:<规范中文名>；英文公司沿用 org:registry_name:<规范英文名>。
说法（都只追加）：
  app.company_ref / reg.applicant_ref   受理号、监管名单指向的公司对象（旧说法不动）
  org.same_as          成员 → 主对象（主对象留中文；外国公司没中文名的留英文）。凭出处才写：listed（上市名单）、same_record（同一字段里一个中文一个英文）、uscc（信用代码相同）；人确认的 method=reviewed
  org.member_of        子公司 → 集团（不并）。来源：上市名单的子公司表、人判断
  org.same_as_candidate / org.member_of_candidate   待人核候选（status=待人核），写明来源（同药桥、同登记号、旧字典别名、模型提的、名字含集团名），一律不自动并
  org.uscc             上市名单里的统一社会信用代码（带出处和确认状态 level）
  org.listing          上市代码（交易所:代码，一家可以有几个；T1-05 加）
  org.catalog_role     目录集的持有人 / 生产企业（公司对象上，一个产品一个角色一条；T1-05 加）
  org.batch_state      成批写入记录（这一批新建的对象，撤回时标已撤回；T1-05 加）
M60 的"确认两家公司是同一家 / 不是 / 是子公司"见 judge_same_company；清单行见 pending_rows。
命令（经 scripts/atlas.sh run core_engine.companies）：build --dry-run | --apply，最后一行是 JSON。

T1-05 补（只改本文件，不加表不迁移）：
  角色：app.company_ref / reg.applicant_ref 带 role（申请人）和原件栏名；目录集的持有人、生产企业写 org.catalog_role（公司对象上，一个产品一个角色一条），
        申办方仍是 trial.sponsor（别处写，这里不动）。四种角色各记各的，不混在一个名单里。
  生效起止：所有关系说法带 valid {from, to, proven_on, basis}；原件没写的记"未知"，没有终止日的不当"现在还有效"，只写"截至 proven_on 原件还这么写"。
  只认官方：同一家（org.same_as）只在"已采原件里写明"时自动并（official_doc、listed_verified、uscc 官方）；名单抄录没在已采原件里核到的、
        同一字段中英并写（规则切出来的）一律转候选（待人核）。三分法：①按规矩真连上 ②规则给出候选 ③库里没有（成员一侧在库里没出现，不写）。
  成批写：--scope 只写样本几家或随机一小批（--sample N --seed S）；每行带 batch；先出预演文件，--apply 时重算并和预演逐行比，一样才写；
        retract / restore 只追加，能整批撤、能恢复。
"""
import hashlib
import json
import random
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
UNKNOWN = "未知"
# 关系说法（会被撤回/恢复的）；多值的说法按 value 里的键区分（候选按对方对象，目录集角色按 key）
REL_PREDICATES = ("app.company_ref", "reg.applicant_ref", "org.same_as", "org.member_of", "org.uscc", "org.listing", "org.catalog_role",
                  "org.same_as_candidate", "org.member_of_candidate", "org.batch_state")
MULTI_KEY = {"org.same_as_candidate": "object_id", "org.member_of_candidate": "object_id", "org.catalog_role": "key", "org.listing": "key"}
TOMBSTONE = {"app.company_ref": {"orgs": [], "status": "revoked"}, "reg.applicant_ref": {"orgs": [], "status": "revoked"},
             "org.same_as": {"status": "revoked"}, "org.member_of": {"status": "revoked"}, "org.uscc": {"status": "revoked"},
             "org.catalog_role": {"status": "revoked"}, "org.listing": {"status": "revoked"}, "org.batch_state": {"state": "retracted"}}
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


def _latest_rows_dated(conn, predicate: str) -> list:
    """同 _latest_rows，另带原件那一行的日期（source_date：受理号是承办日期，名单是公示那一行的日期）。"""
    return conn.execute(text("SELECT DISTINCT ON (subject_id) subject_id, value, version_id, source_date FROM atlas_claims "
                             "WHERE predicate = :p ORDER BY subject_id, claim_id DESC"), {"p": predicate}).all()


def load_listed(path: Path = LISTED_FILE, extra_paths: list | None = None) -> dict:
    """上市名单；extra_paths 是另加的名单文件（如 T1-05 样本），行并在后面，版本号连起来。"""
    listed = json.loads(Path(path).read_text(encoding="utf-8"))
    for p in extra_paths or []:
        more = json.loads(Path(p).read_text(encoding="utf-8"))
        listed = {**listed, "version": f"{listed.get('version')}+{more.get('version')}", "orgs": list(listed["orgs"]) + list(more["orgs"])}
    return listed


def valid_of(v: dict | None, proven_on=None, basis: str = "") -> dict:
    """关系的生效起止。原件写了就记，没写记"未知"；to 未知不等于现在还有效，读的人只能说"截至 proven_on 原件还这么写"。
    from/to 可以是日期，也可以是 {"not_before", "not_after", "basis"}（原件只给了一个区间，如"报告期内完成"）。"""
    v = v or {}
    out = {"from": v.get("from") or UNKNOWN, "to": v.get("to") or UNKNOWN,
           "proven_on": str(v.get("proven_on") or proven_on) if (v.get("proven_on") or proven_on) else UNKNOWN,
           "basis": v.get("basis") or basis}
    return out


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
    for subject, value, version_id, sdate in _latest_rows_dated(conn, "app.companies"):
        ids = []
        for raw in value or []:
            r = split_names(str(raw), rules)
            skipped.update(r["skipped"])
            ids += [add(n) for n in r["names"]]
            for cn, en in r["joint"]:
                joint[(cn_id(cn), en_id(en))].append({"subject": subject, "version_id": version_id})
        refs["application"][subject] = (list(dict.fromkeys(ids)), version_id, sdate)
        sources["app.companies"] += len(value or [])
    for subject, value, version_id, sdate in _latest_rows_dated(conn, "reg.applicant"):
        r = split_names(str(value or ""), rules)
        skipped.update(r["skipped"])
        ids = [add(n) for n in r["names"]]
        for cn, en in r["joint"]:
            joint[(cn_id(cn), en_id(en))].append({"subject": subject, "version_id": version_id})
        refs["regulatory"][subject] = (list(dict.fromkeys(ids)), version_id, sdate)
    # 目录集的持有人、生产企业（fabric 导出：每条 {version_id, url, approval_no, product, holder, manufacturer, seen_on}）
    roles = []
    for row in extra.get("catalog", []):
        for role, field, label in (("持有人", "holder", "上市许可持有人"), ("生产企业", "manufacturer", "生产厂商")):
            for n in split_names(str(row.get(field) or ""), rules)["names"]:
                if n["lang"] != "cn":
                    continue
                roles.append({"org": add(n), "role": role, "approval_no": row.get("approval_no"), "product": row.get("product"),
                              "version_id": row.get("version_id"), "url": row.get("url"), "seen_on": row.get("seen_on"),
                              "field": label, "quote": f"{label}：{row.get(field)}"})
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
    listing: dict[tuple, dict] = {}
    groups = defaultdict(list)
    for row in listed["orgs"]:
        c = re.sub(r"\s+", "", unicodedata.normalize("NFKC", row.get("name_cn") or ""))
        if c:
            groups[c].append(row)
    cores: dict[str, list[str]] = {}
    for c, rows in groups.items():
        main = cn_id(c)
        add({"name": c, "lang": "cn"})
        quote = (rows[0].get("source_note") or "")[:300]
        members: list[tuple[dict, dict, dict | None]] = []

        def nm(a: str) -> dict:
            return {"name": re.sub(r"\s+", "", unicodedata.normalize("NFKC", a)) if CJK.search(a) else a, "lang": "cn" if CJK.search(a) else "en"}

        for row in rows:
            ref = {"list_version": listed.get("version"), "code": row.get("code"), "exchange": row.get("exchange")}
            ev = row.get("evidence") or {}   # T1-05：每个事实带已采原件出处 {version_id, url, page, quote, level}，有就是 official_doc
            for a in [row.get("name_en")] + list(row.get("aliases") or []):
                a = (a or "").strip()
                if a:
                    members.append((nm(a), ref, ev.get("name_en") if a == (row.get("name_en") or "").strip() else (ev.get("aliases") or {}).get(a)))
            for sub in row.get("subsidiaries") or []:
                sc = re.sub(r"\s+", "", unicodedata.normalize("NFKC", sub.get("name_cn") or ""))
                if sc:
                    sid = add({"name": sc, "lang": "cn"})
                    sev = sub.get("evidence")
                    member_of.setdefault(sid, {"group": main, "evidence_kind": "official_doc" if sev else "listed_subsidiary",
                                               "evidence_ref": {**ref, "doc": sev} if sev else ref, "quote": (sev or {}).get("quote") or quote,
                                               "valid": valid_of(sub.get("valid"), basis="" if sub.get("valid") else "名单没写起止")})
                    if (sub.get("name_en") or "").strip():
                        e = add({"name": sub["name_en"].strip(), "lang": "en"})
                        eev = (sub.get("alias_evidence") or {}).get(sub["name_en"].strip())
                        same_as.setdefault(e, {"anchor": sid, "evidence_kind": "official_doc" if eev else "listed",
                                               "evidence_ref": {**ref, "doc": eev} if eev else ref, "quote": (eev or {}).get("quote") or quote})
                    for a in sub.get("aliases") or []:   # 曾用名等：只收原件写明的（带 alias_evidence），否则不收
                        aev = (sub.get("alias_evidence") or {}).get(a)
                        a_id = add(nm(a))
                        if aev and a_id != sid:
                            same_as.setdefault(a_id, {"anchor": sid, "evidence_kind": "official_doc", "evidence_ref": {**ref, "doc": aev},
                                                      "quote": aev.get("quote", "")})
            if row.get("code") and row.get("exchange"):   # 上市代码（硬编号）：样本带已采原件出处；名单抄录的记"候选"
                cev = ev.get("code")
                listing.setdefault((main, f"{row['exchange']}:{row['code']}"), {"exchange": row["exchange"], "code": row["code"],
                                                                                "evidence_ref": {**ref, "doc": cev} if cev else ref,
                                                                                "level": "硬编号" if cev else "候选（名单抄录，已采原件里没核到）",
                                                                                "quote": (cev or {}).get("quote") or quote})
            u = (row.get("uscc") or "").strip().upper()
            if USCC.match(u):
                uev = ev.get("uscc")
                uscc.setdefault(u, {"mains": []})["mains"].append(main)
                uscc[u].update(ref={**ref, "doc": uev} if uev else ref, quote=(uev or {}).get("quote") or quote,
                               level="硬编号" if uev else "候选（名单抄录，已采原件里没核到）")
            for sub in row.get("subsidiaries") or []:   # 子公司自己的信用代码（原件写明才收）
                su, suev = (sub.get("uscc") or "").strip().upper(), (sub.get("alias_evidence") or {}).get("uscc")
                sc = re.sub(r"\s+", "", unicodedata.normalize("NFKC", sub.get("name_cn") or ""))
                if USCC.match(su) and suev and sc:
                    uscc.setdefault(su, {"mains": []})["mains"].append(cn_id(sc))
                    uscc[su].update(ref={**ref, "doc": suev}, quote=suev.get("quote", ""), level="硬编号")
        for n, ref, mev in members:
            mid = add(n)
            if mid == main:
                continue
            if mid in same_as and same_as[mid]["anchor"] != main:
                conflicts.append({"object": mid, "a": same_as[mid]["anchor"], "b": main, "why": "名单里两家都写了这个名字"})
                continue
            same_as.setdefault(mid, {"anchor": main, "evidence_kind": "official_doc" if mev else "listed",
                                     "evidence_ref": {**ref, "doc": mev} if mev else ref, "quote": (mev or {}).get("quote") or quote})
        core_words = {w for w in [re.sub(r"(股份)?有限(责任)?公司$|股份公司$|[(（]集团[)）]|集团$", "", c)] if len(w) >= rules["min_core_len"]}
        core_words |= {a for a in (x for r in rows for x in (r.get("aliases") or [])) if CJK.search(a) and len(a) >= rules["min_core_len"]}
        cores[main] = sorted(core_words)
    for u, d in uscc.items():
        mains = sorted(set(d["mains"]))
        for m in mains[1:]:
            same_as.setdefault(m, {"anchor": mains[0], "evidence_kind": "uscc" if d.get("level") == "硬编号" else "uscc_listed",
                                   "evidence_ref": {**d["ref"], "uscc": u}, "quote": d["quote"]})
    # 名单抄录的对子：fabric 已采官方原件（同一股票代码）里同一份原件两边都写着，才算核到（导出时算好，见 ops/fabric_company_export.py）
    verified = {(cn_id(x["member"]) if CJK.search(x["member"]) else en_id(x["member"]), cn_id(x["anchor"])): x
                for x in extra.get("listed_verified", []) if x.get("both_in_one_doc")}
    for mid, d in same_as.items():
        if d["evidence_kind"] == "listed":
            hit = verified.get((mid, d["anchor"]))
            if hit:
                d.update(evidence_kind="listed_verified", evidence_ref={**d["evidence_ref"], "doc": {"version_id": hit["example"][0][0], "title": hit["example"][0][1],
                                                                                                     "docs_with_both": hit["both_in_one_doc"]}})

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

    # 三分法（T1-05）：①按规矩真连上（已采原件写明，成员在库里出现过；样本的 official_doc 不看出现没出现）
    # ②规则给出候选（名单抄录没核到、同字段中英并写等，成员在库里出现过）→ 转候选待人核  ③库里没有（成员一侧在库里没出现过）→ 不写
    auto_kinds = set(rules.get("auto_same_as") or ["official_doc", "listed_verified", "uscc"])
    present = {o for k in ("application", "regulatory") for v in refs[k].values() for o in v[0]}
    present |= {r[0] for r in conn.execute(text("SELECT DISTINCT value->>'object_id' FROM atlas_claims WHERE predicate = 'trial.sponsor'"))}
    present |= {r[0] for r in conn.execute(text("SELECT object_id FROM atlas_objects WHERE kind = 'org'"))}
    three_way, demoted = [], {}
    for m, d in sorted(same_as.items()):
        auto = d["evidence_kind"] in auto_kinds
        cls = ("①" if (m in present or d["evidence_kind"] == "official_doc") else "③") if auto else ("②" if m in present else "③")
        three_way.append({"member": m, "anchor": d["anchor"], "evidence_kind": d["evidence_kind"], "class": cls})
        if cls != "①":
            demoted[m] = {**d, "class": cls}
    for m in demoted:
        del same_as[m]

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
    ref_counts = Counter(o for ids, *_ in refs["application"].values() for o in ids)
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

    # ⓪ 三分法里的②：规则对上的同一家，只当候选
    src_of = {"listed": "listed_unverified", "same_record": "same_record", "uscc_listed": "listed_unverified"}
    for m, d in sorted(demoted.items()):
        if d["class"] == "②" and d["evidence_kind"] in src_of:
            candidate(m, d["anchor"], src_of[d["evidence_kind"]], 1,
                      f"{rules['candidate_sources'][src_of[d['evidence_kind']]]['label']}：{d['quote'][:200]}；出处 {json.dumps(d['evidence_ref'], ensure_ascii=False)[:150]}")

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
    with_ref = sum(1 for ids, *_ in refs["application"].values() if ids)
    report = {"rules_version": rules["version"], "listed_version": listed.get("version"),
              "objects": {"cn": sum(o.startswith("org:cn_name:") for o in objects), "en": sum(o.startswith("org:registry_name:") for o in objects)},
              "skipped": dict(skipped),
              "same_as": dict(Counter(v["evidence_kind"] for v in same_as.values())),
              "same_as_blocked": {"conflicts": len(conflicts), "joint_ambiguous": joint_ambiguous},
              "member_of": len(member_of), "uscc": len(uscc),
              "candidates": dict(Counter(c["source"] for c in cands.values())), "model_unmatched": model_unmatched,
              "applications": {"total": apps_total, "with_company": with_ref,
                               "share": round(with_ref / apps_total, 4) if apps_total else None},
              "regulatory_with_company": sum(1 for ids, *_ in refs["regulatory"].values() if ids),
              "same_as_three_way": {k: dict(Counter(x["class"] for x in three_way if x["evidence_kind"] == k)) for k in sorted({x["evidence_kind"] for x in three_way})},
              "catalog_roles": dict(Counter(r["role"] for r in roles)), "listing": len(listing)}
    return {"objects": objects, "refs": refs, "same_as": same_as, "member_of": member_of, "uscc": uscc, "candidates": list(cands.values()),
            "conflicts": conflicts, "root": root, "ref_counts": ref_counts, "report": report, "three_way": three_way, "roles": roles,
            "present": present, "listing": listing}


# ── 写库（只追加，可重跑）──────────────────────────────────────────────
def _insert_many(conn, rows: list[dict]):
    for i in range(0, len(rows), 5000):
        conn.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method, version_id, quote) "
                          "VALUES (:subject_id, :predicate, CAST(:value AS jsonb), :method, :version_id, :quote)"),
                     [{**r, "value": json.dumps(r["value"], ensure_ascii=False), "version_id": r.get("version_id"),
                       "quote": (r.get("quote") or "")[:300]} for r in rows[i:i + 5000]])


def product_id(approval_no: str) -> str:
    """和 T1-06 上市产品对象同一个写法：全角转半角、去空格。只作指向，产品对象有没有建不影响这里。"""
    return "product:approval_cn:" + re.sub(r"\s+", "", unicodedata.normalize("NFKC", approval_no or ""))


LEVEL_OF = {"official_doc": "官方成对出现", "listed_verified": "官方成对出现（名单抄录，已采原件核到）", "uscc": "硬编号"}


def expand_scope(plan: dict, seeds) -> set:
    """范围：种子对象，加上和它们"同一家"或"母子"相连的对象（来回扩到不再变）。"""
    s = set(seeds)
    while True:
        n = len(s)
        for m, d in plan["same_as"].items():
            if m in s or d["anchor"] in s:
                s |= {m, d["anchor"]}
        for ch, d in plan["member_of"].items():
            if ch in s or d["group"] in s:
                s |= {ch, d["group"]}
        if len(s) == n:
            return s


def scope_plan(plan: dict, scope: set) -> dict:
    """只留范围内的：对象、指向（受理号/名单上只留范围内的公司，标 partial）、同一家、母子、信用代码、两端都在范围内的候选、目录集角色。"""
    refs = {}
    for k, rs in plan["refs"].items():
        refs[k] = {}
        for subj, (ids, vid, sdate, *_) in rs.items():
            keep = [o for o in ids if o in scope]
            if keep:
                refs[k][subj] = (keep, vid, sdate, len(keep) < len(ids))
    return {**plan, "objects": {o: n for o, n in plan["objects"].items() if o in scope}, "refs": refs,
            "same_as": {m: d for m, d in plan["same_as"].items() if m in scope},
            "member_of": {c: d for c, d in plan["member_of"].items() if c in scope},
            "uscc": {u: {**d, "mains": [m for m in d["mains"] if m in scope]} for u, d in plan["uscc"].items() if any(m in scope for m in d["mains"])},
            "candidates": [c for c in plan["candidates"] if c["subject"] in scope and c["other"] in scope],
            "roles": [r for r in plan.get("roles", []) if r["org"] in scope],
            "listing": {k: v for k, v in plan.get("listing", {}).items() if k[0] in scope},
            "three_way": [x for x in plan.get("three_way", []) if x["member"] in scope]}


def pick_pairs(plan: dict, sample: int | None, seed: int, classes=("①", "②"), exclude_kinds=("official_doc",)) -> list[dict]:
    """放量那一批的随机小批：从三分法的①②里按种子随机抽 N 对（不取前 N 个）。样本（official_doc）另一批写，不算在里面。"""
    pool = sorted((x for x in plan.get("three_way", []) if x["class"] in classes and x["evidence_kind"] not in exclude_kinds),
                  key=lambda x: (x["member"], x["anchor"]))
    return pool if not sample or sample >= len(pool) else sorted(random.Random(seed).sample(pool, sample), key=lambda x: (x["member"], x["anchor"]))


def read_latest(conn) -> dict:
    """每个关系说法（按主语、谓词、多值键）现在最新的值和来路；候选按对子。"""
    latest = {}
    for pred in ("app.company_ref", "reg.applicant_ref", "org.same_as", "org.member_of", "org.uscc"):
        latest[pred] = {s: (v, m) for s, v, m in conn.execute(text(
            "SELECT DISTINCT ON (subject_id) subject_id, value, method FROM atlas_claims WHERE predicate = :p ORDER BY subject_id, claim_id DESC"), {"p": pred})}
    for pred in ("org.same_as_candidate", "org.member_of_candidate", "org.catalog_role", "org.listing"):
        k = MULTI_KEY[pred]
        latest[pred] = {(s, v.get(k)): (v, m) for s, v, m in conn.execute(text(
            f"SELECT DISTINCT ON (subject_id, value->>'{k}') subject_id, value, method FROM atlas_claims "
            f"WHERE predicate = :p ORDER BY subject_id, value->>'{k}', claim_id DESC"), {"p": pred})}
    latest["objects"] = {r[0] for r in conn.execute(text("SELECT object_id FROM atlas_objects WHERE kind = 'org'"))}
    return latest


def plan_rows(plan: dict, rules: dict, latest: dict, batch: str | None = None, by: str = "") -> tuple[list[dict], list[dict], dict]:
    """要写的对象和说法（纯计算，不碰库）。latest 见 read_latest。返回 (新对象, 说法行, 报数)。batch 给了就每行带 batch。"""
    def tag(v: dict) -> dict:
        return {**v, "batch": batch, "by": by} if batch else v

    def doc_vid(ref) -> str | None:   # 出处是已采原件的，说法行的 version_id 就填那份原件的版本
        return ((ref or {}).get("doc") or {}).get("version_id") if isinstance(ref, dict) else None

    objs = [_obj(o, n) for o, n in sorted(plan["objects"].items()) if o not in latest.get("objects", set())]
    rows, skipped_human = [], 0
    for kind, pred, field in (("application", "app.company_ref", "企业名称"), ("regulatory", "reg.applicant_ref", "申请人")):
        for subject, (ids, vid, sdate, *rest) in sorted(plan["refs"][kind].items()):
            cur = (latest[pred].get(subject) or ({},))[0] or {}
            if not ids or (cur.get("orgs") == ids and cur.get("role") == "申请人"):
                continue
            value = {"orgs": ids, "role": "申请人", "role_field": field,
                     "valid": valid_of(None, proven_on=sdate, basis="原件这一行的日期（受理号是承办日期，名单是那一行的日期）；原件没写起止")}
            if rest and rest[0]:
                value["partial"] = True   # 只写了范围内的公司，这一行原件里还有别的公司
            rows.append({"subject_id": subject, "predicate": pred, "value": tag(value), "method": "registry", "version_id": vid,
                         "quote": "；".join(objects_name(plan, o) for o in ids)})
    for member, d in sorted(plan["same_as"].items()):
        cur = latest["org.same_as"].get(member)
        value = {"anchor": {"type": "object", "object_id": d["anchor"]}, "status": "matched", "evidence_kind": d["evidence_kind"],
                 "evidence_ref": d["evidence_ref"], "level": ((d["evidence_ref"].get("doc") or {}).get("level") if isinstance(d["evidence_ref"], dict) else None)
                 or LEVEL_OF.get(d["evidence_kind"], "官方成对出现")}
        if cur and (cur[1] == "reviewed" or (cur[0].get("anchor") == value["anchor"] and cur[0].get("status") == "matched")):
            skipped_human += cur[1] == "reviewed"
            continue
        rows.append({"subject_id": member, "predicate": "org.same_as", "value": tag(value), "method": "registry", "quote": d["quote"],
                     "version_id": doc_vid(d["evidence_ref"])})
    for child, d in sorted(plan["member_of"].items()):
        value = {"group": {"object_id": d["group"]}, "status": "matched", "evidence_kind": d["evidence_kind"], "evidence_ref": d["evidence_ref"],
                 "valid": d.get("valid") or valid_of(None, basis="名单没写起止")}
        cur = latest["org.member_of"].get(child)
        if not cur or (cur[1] != "reviewed" and (cur[0].get("group") != value["group"] or cur[0].get("status") != "matched")):
            rows.append({"subject_id": child, "predicate": "org.member_of", "value": tag(value), "method": "registry", "quote": d["quote"],
                         "version_id": doc_vid(d["evidence_ref"])})
    for u, d in sorted(plan["uscc"].items()):
        for main in sorted(set(d["mains"])):
            value = {"uscc": u, "evidence_ref": d["ref"], "level": d.get("level", "硬编号")}
            cur = (latest["org.uscc"].get(main) or ({},))[0] or {}
            if cur.get("uscc") != u or cur.get("level") != value["level"]:
                rows.append({"subject_id": main, "predicate": "org.uscc", "value": tag(value), "method": "registry", "quote": d["quote"],
                             "version_id": doc_vid(d["ref"])})
    for (main, key), d in sorted(plan.get("listing", {}).items()):
        cur = (latest["org.listing"].get((main, key)) or ({},))[0] or {}
        value = {"key": key, "exchange": d["exchange"], "code": d["code"], "evidence_ref": d["evidence_ref"], "level": d["level"], "status": "matched"}
        if cur.get("status") == "matched" and cur.get("level") == d["level"]:
            continue
        rows.append({"subject_id": main, "predicate": "org.listing", "value": tag(value), "method": "registry", "quote": d["quote"],
                     "version_id": doc_vid(d["evidence_ref"])})
    for r in sorted(plan.get("roles", []), key=lambda r: (r["org"], r["role"], r["approval_no"] or "", r["version_id"] or "")):
        key = f"{r['role']}|{r['approval_no']}"
        cur = (latest["org.catalog_role"].get((r["org"], key)) or ({},))[0] or {}
        if cur.get("status") != "revoked" and cur.get("version_id") == r["version_id"]:
            continue
        value = {"key": key, "role": r["role"], "approval_no": r["approval_no"], "product": r["product"], "product_object_id": product_id(r["approval_no"]),
                 "field": r["field"], "url": r["url"], "version_id": r["version_id"], "status": "matched",
                 "valid": valid_of(None, proven_on=r.get("seen_on"), basis="目录集采到那天这一栏这么写；目录集没写生效起止")}
        rows.append({"subject_id": r["org"], "predicate": "org.catalog_role", "value": tag(value), "method": "registry", "version_id": r["version_id"],
                     "quote": r["quote"]})
    cand_new = cand_kept = 0
    for c in sorted(plan["candidates"], key=lambda c: (c["relation"], c["subject"], c["other"])):
        pred = "org.member_of_candidate" if c["relation"] == "subsidiary" else "org.same_as_candidate"
        value = {"object_id": c["other"], "status": PENDING, "source": c["source"], "source_label": rules["candidate_sources"][c["source"]]["label"],
                 "score": c["score"], "evidence": c["evidence"], "relation": c["relation"]}
        seen = [(latest[pred].get((c["subject"], c["other"])) or (None,))[0], (latest[pred].get((c["other"], c["subject"])) or (None,))[0]]
        if any(s and s.get("status") not in (PENDING, REVOKED) for s in seen):   # 人已经判过（确认/不同）：不再提
            cand_kept += 1
            continue
        if any(s and s.get("status") == PENDING and all(s.get(k) == value[k] for k in ("source", "score", "evidence")) for s in seen):
            continue
        rows.append({"subject_id": c["subject"], "predicate": pred, "value": tag(value), "method": "model" if c["source"] == "model_proposal" else "registry",
                     "quote": c["evidence"]})
        cand_new += 1
    if batch:   # 写入记录：这一批新建的对象各记一条，撤回时据此标"已撤回"
        rows += [{"subject_id": o["object_id"], "predicate": "org.batch_state", "value": {"state": "created", "batch": batch, "by": by},
                  "method": "registry", "quote": f"第 {batch} 批新建"} for o in objs]
    return objs, rows, {"objects_new": len(objs), "claims": len(rows), "by_predicate": dict(Counter(r["predicate"] for r in rows)),
                        "candidates_new": cand_new, "candidates_left_alone_because_judged": cand_kept, "same_as_left_alone_reviewed": skipped_human}


def rows_digest(objs: list[dict], rows: list[dict]) -> str:
    return hashlib.sha256(json.dumps([objs, rows], ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def insert_rows(conn, objs: list[dict], rows: list[dict]):
    conn.execute(text(f"SET LOCAL statement_timeout = '{SQL_TIMEOUT}'"))
    for i in range(0, len(objs), 5000):
        conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) VALUES (:object_id, :kind, :id_scheme, :id_value, :name) "
                          "ON CONFLICT (object_id) DO NOTHING"), objs[i:i + 5000])
    _insert_many(conn, rows)


def apply_plan(conn, plan: dict, rules: dict, batch: str | None = None, by: str = "") -> dict:
    conn.execute(text(f"SET LOCAL statement_timeout = '{SQL_TIMEOUT}'"))
    objs, rows, rep = plan_rows(plan, rules, read_latest(conn), batch, by)
    # 和 M66 一样：对象全量提供（已存在的跳过），说法只追加
    all_objs = [_obj(o, n) for o, n in plan["objects"].items()]
    insert_rows(conn, all_objs, rows)
    return {"objects_offered": len(all_objs), "claims_appended": len(rows), **rep}


# ── 撤回、恢复（只追加）────────────────────────────────────────────────
def claim_key(predicate: str, subject: str, value: dict) -> tuple:
    return (subject, predicate, (value or {}).get(MULTI_KEY[predicate]) if predicate in MULTI_KEY else "")


def retract_rows(batch_claims: list[tuple], history: dict, batch: str, by: str, reason: str) -> tuple[list[dict], list[dict]]:
    """batch_claims: [(claim_id, subject, predicate, value, method)]，是这一批写的行；history: 键 → [(claim_id, value, method)]（按 claim_id 升序，含这一批）。
    每个键：现在最新一条若还是这一批写的，就追加"这一批之前的样子"（没有就写撤销墓碑）；若后来别人又写过，不动，列进 skipped。"""
    first, last = {}, {}
    for cid, s, p, v, m in sorted(batch_claims):
        k = claim_key(p, s, v)
        first.setdefault(k, cid)
        last[k] = cid
    out, skipped = [], []
    for k in sorted(first):
        subject, pred, mk = k
        hist = history.get(k, [])
        if not hist or hist[-1][0] != last[k]:
            skipped.append({"subject": subject, "predicate": pred, "key": mk, "why": "这一批之后又有新说法（可能是人判的），不撤"})
            continue
        prior = [h for h in hist if h[0] < first[k]]
        if prior:
            value, method = {**prior[-1][1]}, prior[-1][2]
        else:
            value, method = {**TOMBSTONE.get(pred, {"status": REVOKED})}, "registry"
            if pred in ("org.same_as_candidate", "org.member_of_candidate"):
                value = {"object_id": mk, "status": REVOKED}
            elif pred in ("org.catalog_role", "org.listing"):
                value["key"] = mk
        value.pop("batch", None)
        value.update(retracts=batch, by=by, reason=reason)
        out.append({"subject_id": subject, "predicate": pred, "value": value, "method": method, "quote": f"撤回第 {batch} 批：{reason}"[:300]})
    return out, skipped


def restore_rows(batch_claims: list[tuple], history: dict, batch: str, by: str) -> list[dict]:
    """撤回的恢复：键的最新一条是"撤回第 batch 批"的，把这一批写的那条原样再追加一遍（带 restores）。"""
    last = {}
    for cid, s, p, v, m in sorted(batch_claims):
        if not (v or {}).get("restores"):
            last[claim_key(p, s, v)] = (v, m)
    out = []
    for k, (v, m) in sorted(last.items()):
        hist = history.get(k, [])
        if hist and (hist[-1][1] or {}).get("retracts") == batch:
            out.append({"subject_id": k[0], "predicate": k[1], "value": {**v, "restores": batch, "by": by}, "method": m,
                        "quote": f"恢复第 {batch} 批"})
    return out


def _batch_history(conn, batch: str) -> tuple[list[tuple], dict]:
    conn.execute(text("SET LOCAL statement_timeout = '600s'"))
    bc = [tuple(r) for r in conn.execute(text("SELECT claim_id, subject_id, predicate, value, method FROM atlas_claims "
                                              "WHERE predicate = ANY(:p) AND value->>'batch' = :b ORDER BY claim_id"), {"p": list(REL_PREDICATES), "b": batch})]
    subs = sorted({r[1] for r in bc})
    hist = defaultdict(list)
    if subs:
        for cid, s, p, v, m in conn.execute(text("SELECT claim_id, subject_id, predicate, value, method FROM atlas_claims "
                                                 "WHERE subject_id = ANY(:s) AND predicate = ANY(:p) ORDER BY claim_id"), {"s": subs, "p": list(REL_PREDICATES)}):
            hist[claim_key(p, s, v)].append((cid, v, m))
    return bc, hist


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


def _scope_ids(names: list[str]) -> set:
    return {n if n.startswith("org:") else (cn_id(re.sub(r"\s+", "", unicodedata.normalize("NFKC", n))) if CJK.search(n) else en_id(n)) for n in names}


def spot_sheet(preview: dict, per_class: int, seed: int) -> list[dict]:
    """随机抽检单：按类（说法 + 来路/角色/候选来源）每类随机抽 per_class 条（不足就全拿），种子固定可复现。判、理由两栏空着给人或 AI 抽检员填。"""
    by_cls = defaultdict(list)
    for r in preview["rows"]:
        v = r["value"]
        if r["predicate"] == "org.batch_state":
            continue
        cls = r["predicate"] + "/" + str(v.get("evidence_kind") or v.get("role") or v.get("source") or v.get("level") or "")
        by_cls[cls].append(r)
    out = []
    for cls in sorted(by_cls):
        rows = sorted(by_cls[cls], key=lambda r: json.dumps(r, ensure_ascii=False, sort_keys=True))
        pick = rows if len(rows) <= per_class else random.Random(f"{seed}:{cls}").sample(rows, per_class)
        for r in pick:
            v = r["value"]
            other = (v.get("anchor") or {}).get("object_id") or (v.get("group") or {}).get("object_id") or v.get("object_id") or v.get("uscc") \
                or v.get("approval_no") or "、".join(v.get("orgs") or [])
            ev = v.get("evidence_ref") if isinstance(v.get("evidence_ref"), dict) else {}
            doc = (ev or {}).get("doc") or {}
            out.append({"类": cls, "类内条数": len(rows), "主语": r["subject_id"], "对方": other, "版本": r.get("version_id") or doc.get("version_id") or "",
                        "位置": doc.get("page") or v.get("field") or v.get("role_field") or "", "原话": r.get("quote") or "",
                        "起止": json.dumps(v.get("valid"), ensure_ascii=False) if v.get("valid") else "", "判": "", "理由": "", "判的人": ""})
    return out


def main(argv=None) -> int:
    import argparse
    import csv

    from db.session import get_engine

    p = argparse.ArgumentParser(prog="python -m core_engine.companies")
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="建公司对象、挂指向、写出处并上的说法、写候选（候选一律待人核）")
    g = b.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true", help="只算（只读事务），报数；带 --out 写预演文件")
    g.add_argument("--apply", action="store_true", help="真写（只追加）；带 --plan 时重算并和预演逐行比，一样才写")
    b.add_argument("--extra-file", help="fabric 侧只读导出的 JSON（ops/fabric_company_export.py：名字、同登记号对子、目录集角色、名单对子核对）")
    b.add_argument("--listed-extra", action="append", default=[], help="另加的名单文件（如 ontology/company_sample_t105.json），可给多次")
    b.add_argument("--model-file", help="模型提的候选 JSON：[{cn, en, reason, score}]（不在这里调模型）")
    b.add_argument("--no-dict", action="store_true", help="不读旧字典")
    b.add_argument("--snapshot", action="store_true", help="dry-run 时附上恒瑞、宜联、百济三家的现状")
    b.add_argument("--scope-names", help="只写这几家（JSON：名字或对象号的列表），连带同一家、母子相连的对象")
    b.add_argument("--scope-pairs", action="store_true", help="只写三分法①②里的对子（放量那一批），配 --sample N --seed S 随机一小批")
    b.add_argument("--sample", type=int, help="随机抽 N 对（不取前 N 个）")
    b.add_argument("--seed", type=int, default=20261202)
    b.add_argument("--batch", help="批号；成批写必须带，撤回靠它")
    b.add_argument("--by", default="", help="谁执行的")
    b.add_argument("--out", help="dry-run：预演文件写到这里")
    b.add_argument("--plan", help="apply：预演文件，重算后逐行比，一样才写")
    for name in ("retract", "restore"):
        r = sub.add_parser(name, help="撤回 / 恢复一批（只追加）；不带 --apply 只报会加几行")
        r.add_argument("--batch", required=True)
        r.add_argument("--by", required=True)
        r.add_argument("--apply", action="store_true")
        if name == "retract":
            r.add_argument("--reason", required=True)
    s = sub.add_parser("spot-sheet", help="从预演文件随机抽抽检单（每类 N 条，种子固定）")
    s.add_argument("--plan", required=True)
    s.add_argument("--per-class", type=int, default=200)
    s.add_argument("--seed", type=int, default=20261202)
    s.add_argument("--out", required=True)
    sub.add_parser("pending", help="打印等人核的公司候选（M60 清单的行）").add_argument("--limit", type=int, default=20)
    args = p.parse_args(argv)
    if args.command == "spot-sheet":
        rows = spot_sheet(json.loads(Path(args.plan).read_text(encoding="utf-8")), args.per_class, args.seed)
        with open(args.out, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["类"])
            w.writeheader()
            w.writerows(rows)
        print(json.dumps({"rows": len(rows), "classes": dict(Counter(r["类"] for r in rows)), "out": args.out}, ensure_ascii=False))
        return 0
    engine = get_engine()
    if args.command == "pending":
        with engine.connect() as conn:
            conn.execute(text("SET LOCAL statement_timeout = '60s'"))
            print(json.dumps(pending_rows(conn, args.limit), ensure_ascii=False))
        return 0
    if args.command in ("retract", "restore"):
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            bc, hist = _batch_history(conn, args.batch)
        if args.command == "retract":
            rows, skipped = retract_rows(bc, hist, args.batch, args.by, args.reason)
        else:
            rows, skipped = restore_rows(bc, hist, args.batch, args.by), []
        res = {"command": args.command, "batch": args.batch, "batch_claims": len(bc), "rows_to_append": len(rows),
               "by_predicate": dict(Counter(r["predicate"] for r in rows)), "skipped": skipped[:50], "applied": False}
        if args.apply and rows:
            with engine.begin() as conn:
                _insert_many(conn, rows)
            res["applied"] = True
        print(json.dumps(res, ensure_ascii=False))
        return 0
    rules = load_rules()
    extra = json.loads(Path(args.extra_file).read_text(encoding="utf-8")) if args.extra_file else None
    model = json.loads(Path(args.model_file).read_text(encoding="utf-8")) if args.model_file else None
    listed = load_listed(LISTED_FILE, args.listed_extra)
    scoped = bool(args.scope_names or args.scope_pairs)
    if args.apply and scoped and not (args.batch and args.by.strip() and args.plan):
        print(json.dumps({"error": "成批写要带 --batch、--by 和 --plan（预演文件）"}, ensure_ascii=False))
        return 2
    with engine.connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text("SET LOCAL statement_timeout = '600s'"))
        dict_aliases = None if args.no_dict else load_dict_aliases(conn)
        plan = build_plan(conn, rules, listed=listed, extra=extra, dict_aliases=dict_aliases, model_pairs=model)
        snap = _snapshot(conn, plan, {"恒瑞": "恒瑞", "宜联": "宜联", "百济": "百济神州"}) if args.snapshot else None
        picked = None
        if args.scope_names:
            plan = scope_plan(plan, expand_scope(plan, _scope_ids(json.loads(Path(args.scope_names).read_text(encoding="utf-8")))))
        elif args.scope_pairs:
            picked = pick_pairs(plan, args.sample, args.seed)
            ends = {x["member"] for x in picked} | {x["anchor"] for x in picked}
            plan = scope_plan(plan, ends)
        latest = read_latest(conn)
    objs, rows, rep = plan_rows(plan, rules, latest, args.batch, args.by.strip())
    digest = rows_digest(objs, rows)
    result = {"mode": "dry-run" if args.dry_run else "apply", "report": plan["report"], "conflicts": plan["conflicts"][:20],
              "scoped": scoped, "batch": args.batch, "would_write": rep, "digest": digest,
              "three_way_in_scope": dict(Counter(x["class"] for x in plan.get("three_way", [])))}
    if picked is not None:
        result["pairs"] = {"picked": len(picked), "sample": args.sample, "seed": args.seed, "by_class": dict(Counter(x["class"] for x in picked))}
    if snap:
        result["snapshot"] = snap
    if args.dry_run and args.out:
        Path(args.out).write_text(json.dumps({**result, "objects": objs, "rows": rows, "three_way": plan.get("three_way", []),
                                              "picked": picked}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    if args.apply:
        if args.plan:
            want = json.loads(Path(args.plan).read_text(encoding="utf-8"))
            if want.get("digest") != digest:
                print(json.dumps({**result, "error": "重算的结果和预演文件不一样（库或原件变了），没写；请重新预演给人看"}, ensure_ascii=False))
                return 3
        with engine.begin() as conn:
            if scoped:
                insert_rows(conn, objs, rows)
                result["applied"] = {"objects_new": len(objs), "claims_appended": len(rows)}
            else:
                result["applied"] = apply_plan(conn, plan, rules, args.batch, args.by.strip())
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
