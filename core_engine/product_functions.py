"""
《09》本体函数里链一的两个 ★：产品.档案、成分.产品列表。只读。页面、卡、问答都调这里，不各自查库。

固定入参：业务日、所知日（阶段 1 只按今天算；传了别的日子就回“这个历史口径还没开放”，不悄悄给今天的答案）。
固定五样输出：清单（每行带出处：原件、哪一版、哪一栏，标“事实”或“线索”）、合计数（按清单里不重复的对象数，线索不计）、
口径声明、状态（正常 / 覆盖不全 / 对象没认准 / 撞到多个候选请选）、函数版本。
取数的地方两种：DbSource 读对象册和说法表（正式用）；PreviewSource 读预演文件（库里还没写时本地看小样、测试用）。
另：找对象、出处两个 ★ 复用对象页现有的 search 和 fetch_sources，不另写。
"""
import time
from datetime import date

from sqlalchemy import text

from core_engine import products as P
from core_engine import provenance

VERSION = {"产品.档案": "5", "成分.产品列表": "3"}
STATUS = {"ok": "正常", "partial": "覆盖不全", "unresolved": "对象没认准", "ambiguous": "撞到多个候选请选"}
NOT_OPEN = "这个历史口径还没开放"
CATALOG_FULLY_LOADED = False  # 目录集整批进对象册（阶段 2）以后改成 True，成分.产品列表 才可能报“正常”
CLUE = "可能相关，待核对"
SAME_NAME_NOTE = "同名公司对象（候选，待人核）"

# 药学七个方向里挂在“上市产品”这一层的（《08》第三节）：制剂、质量、临床药学、药事管理。药理、生物药挂成分层，不在产品页；
# 中药不适用于化学药品，不列。同一份原件写明了的槽位照填、带出处（第二格是取数的说法名），真没来源的写“未知”。
SLOTS = (
    ("制剂", (("剂型", "product.dosage_form"), ("给药途径", None), ("规格", "product.strength"), ("释药和递送技术", None), ("关键辅料", None),
              ("处方工艺要点", None), ("改良型新药的类别", None), ("对应的参比制剂", None))),
    ("质量", (("质量事件（检查缺陷、警告信、召回）", None), ("缺陷对应的法规条款", None), ("严重程度", None), ("处置和整改", None))),
    ("临床药学", (("说明书（各版本）", None), ("黑框警告", None), ("禁忌", None), ("相互作用", None), ("特殊人群", None), ("用法用量", None),
                  ("安全通讯、撤市", None))),
    ("药事管理", (("是不是参比制剂", "product.is_reference"), ("一致性评价", "consistency"), ("数据保护期", None), ("医保目录", None),
                  ("集采中选", None), ("挂网价", None))),
)
CONSISTENCY_PASSED = "通过质量和疗效一致性评价"  # 收录类别写这个 = 一致性评价已通过（出处指“收录类别”一栏）
DATE_LABEL = "目录集写的批准日期"  # 不一定是首次获批：老批文号（如 1991 年的）在目录集里可能写近年的日期
SECTION_ORDER = ("身份", "名字", "属性", "成分", "上市许可持有人", "生产企业")


def _today() -> str:
    return date.today().isoformat()


def _refuse_dates(business_date, known_date) -> bool:
    return any(d not in (None, "", _today()) for d in (business_date, known_date))


def _shell(fn: str, params: dict) -> dict:
    return {"function": fn, "version": VERSION[fn], "params": params, "rows": [], "clues": [], "total": None, "statement": "", "status": None}


def _status(code: str, note: str = "") -> dict:
    return {"code": code, "text": STATUS[code], "note": note}


def live_claims(claims: list[dict]) -> list[dict]:
    """去掉被撤回批次写的说法。撤回、恢复按说法编号先后算，最后一条算数。"""
    state: dict = {}
    for c in sorted(claims, key=lambda c: c.get("claim_id") or 0):
        if c["predicate"] in (P.RETRACT, P.RESTORE):
            state[(c["value"] or {}).get("batch")] = c["predicate"] == P.RETRACT
    dead = {b for b, gone in state.items() if gone}
    return [c for c in claims if c["predicate"] in P.PREDICATES and (c["value"] or {}).get("batch") not in dead]


# ── 取数：正式库 ─────────────────────────────────────────────────────────
class DbSource:
    def __init__(self, engine=None, sources=None):
        from core_engine import object_page

        self.engine = engine
        self._sources = sources or object_page.fetch_sources

    def _conn(self):
        from db.session import get_engine

        return (self.engine or get_engine()).connect()

    def object(self, ref: str) -> dict | None:
        with self._conn() as c:
            r = c.execute(text("SELECT object_id, kind, id_scheme, id_value, name FROM atlas_objects WHERE object_id = :o"), {"o": ref}).mappings().first()
            return dict(r) if r else None

    def claims(self, ref: str) -> list[dict]:
        with self._conn() as c:
            return [dict(r) for r in c.execute(text(
                "SELECT claim_id, subject_id, predicate, value, method, version_id, quote, event_date, source_date, created_at FROM atlas_claims "
                "WHERE subject_id = :o AND predicate LIKE 'product.%' ORDER BY claim_id"), {"o": ref}).mappings()]

    def products_of(self, drug_ref: str, candidates: bool = False) -> list[str]:
        cond = "value->'candidate_refs' ? :d" if candidates else "value->>'object_id' = :d"
        with self._conn() as c:
            return [r[0] for r in c.execute(text(f"SELECT DISTINCT subject_id FROM atlas_claims WHERE predicate = 'product.ingredient' "
                                                 f"AND {cond} LIMIT 2000"), {"d": drug_ref})]

    def drugs(self, oids: list[str]) -> dict:
        if not oids:
            return {}
        with self._conn() as c:
            ident = P.load_identity(c, oids)
            names = dict(c.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:o)"), {"o": list(oids)}).all())
        return {o: {"name": names.get(o) or o.split(":")[-1], "ident": ident} for o in oids if o in names}

    def brand_objects(self, ref: str, keys: set[str]) -> list[dict]:
        with self._conn() as c:
            return P.brand_objects(c, keys)

    def sources(self, vids: list[str]) -> dict:
        return self._sources(vids)

    def orgs_named(self, names: list[str]) -> dict:
        """名字整串相同的公司对象：{名字: [{ref, name}]}。只当候选。"""
        if not names:
            return {}
        out: dict = {}
        with self._conn() as c:
            for oid, name in c.execute(text("SELECT object_id, name FROM atlas_objects WHERE kind = 'org' AND name = ANY(:n) ORDER BY object_id LIMIT 50"),
                                       {"n": list(names)}):
                out.setdefault(name, []).append({"ref": oid, "name": name})
        return out


# ── 取数：预演文件（库里还没写）──────────────────────────────────────────
class PreviewSource:
    def __init__(self, plan: dict):
        self.plan = plan
        self.ctx = plan.get("context") or {}
        self._claims = [{**c, "claim_id": i + 1, "created_at": None} for i, c in enumerate(plan["claims"])]

    def object(self, ref):
        return next((dict(o) for o in self.plan["objects"] if o["object_id"] == ref), None)

    def claims(self, ref):
        return [c for c in self._claims if c["subject_id"] == ref]

    def products_of(self, drug_ref, candidates=False):
        hit = (lambda v: drug_ref in (v.get("candidate_refs") or [])) if candidates else (lambda v: v.get("object_id") == drug_ref)
        return list(dict.fromkeys(c["subject_id"] for c in self._claims if c["predicate"] == "product.ingredient" and hit(c["value"] or {})))

    def drugs(self, oids):
        known = self.ctx.get("drugs") or {}
        ident = {o: {"status": d.get("status"), "audit": d.get("audit"), "method": d.get("method"),
                     "anchor": {"type": d.get("anchor_type") or ("skeleton" if d.get("status") == "matched" else None)}} for o, d in known.items()}
        return {o: {"name": known[o]["name"], "ident": ident} for o in oids if o in known}

    def brand_objects(self, ref, keys):
        return (self.ctx.get("brand_objects") or {}).get(ref, [])

    def sources(self, vids):
        s = self.ctx.get("sources") or {}
        return {v: s[v] for v in vids if v in s}

    def orgs_named(self, names):
        known = self.ctx.get("orgs_named") or {}
        return {n: known[n] for n in names if n in known}


# ── 一行的出处 ───────────────────────────────────────────────────────────
def _source(c: dict, src_map: dict) -> dict:
    s = src_map.get(c.get("version_id")) or {}
    v = c.get("value") or {}
    seen = s.get("first_seen_at") or (c.get("created_at").isoformat() if hasattr(c.get("created_at"), "isoformat") else None)
    # 哪一版：和对象页同一套（core_engine/provenance）：version_id + version_label（前 12 位；没有写“版本未知”）
    return provenance.stamp({"doc": P.SOURCE_LABEL, "title": s.get("title") or "", "url": s.get("url"),
                             "version": f"{str(seen)[:10]} 采到的那一版" if seen else "采到的那一版", "at": v.get("at") or "",
                             "quote": c.get("quote") or "", "published_at": s.get("published_at"), "missing": bool(c.get("version_id")) and not s},
                            c.get("version_id"))


def _valid(v: dict) -> dict:
    return {"from": v.get("valid_from") or "未知", "to": v.get("valid_to") or "未知"}


# ── 产品.档案 ────────────────────────────────────────────────────────────
def product_profile(ref: str, business_date: str | None = None, known_date: str | None = None, src=None) -> dict:
    out = _shell("产品.档案", {"产品": ref, "业务日": business_date or _today(), "所知日": known_date or _today()})
    if _refuse_dates(business_date, known_date):
        return {**out, "refused": NOT_OPEN, "statement": NOT_OPEN + "：阶段 1 只按今天的归属、今天所知算。"}
    src = src or DbSource()
    obj = src.object(ref) if ref.startswith(P.KIND + ":") else None
    if not obj:
        return {**out, "status": _status("unresolved", "没有这个上市产品"), "statement": "没有找到这个批准文号对应的上市产品。"}
    claims = live_claims(src.claims(ref))
    if not claims:
        return {**out, "status": _status("unresolved", "这个产品写入的说法已整批撤回"), "statement": "这个产品写入的说法已整批撤回，不再列出。",
                "product": {"name": obj["name"], "approval_no": obj["id_value"], "country": P.COUNTRY}}
    smap = src.sources([c["version_id"] for c in claims if c.get("version_id")])
    ing_refs = [r for c in claims if c["predicate"] == "product.ingredient"
                for r in ([c["value"].get("object_id")] if c["value"].get("object_id") else []) + list(c["value"].get("candidate_refs") or [])]
    drugs = src.drugs(list(dict.fromkeys(ing_refs)))
    rows = []
    first = claims[0]
    ident_src = {**_source(first, smap), "at": P.COL["approval_no"], "quote": f"{P.COL['approval_no']}：{obj['id_value']}"}
    rows.append({"section": "身份", "label": "国家或地区", "text": P.COUNTRY, "nature": "事实", "source": ident_src})
    rows.append({"section": "身份", "label": "批准文号", "text": obj["id_value"], "nature": "事实", "source": ident_src})
    labels = {"product.dosage_form": "剂型", "product.strength": "规格", "product.approval_date": DATE_LABEL, "product.is_reference": "参比制剂",
              "product.catalog_class": "收录类别"}
    for c in claims:
        v, s = c["value"], _source(c, smap)
        if c["predicate"] == "product.alias":
            rows.append({"section": "名字", "label": v["kind"], "text": v["text"], "nature": "事实", "source": s})
        elif c["predicate"] in labels:
            rows.append({"section": "属性", "label": labels[c["predicate"]], "text": v["text"], "nature": "事实", "source": s})
        elif c["predicate"] in ("product.holder", "product.manufacturer"):
            sec = "上市许可持有人" if c["predicate"] == "product.holder" else "生产企业"
            row = {"section": sec, "label": sec + (f"（{v['note']}）" if v.get("note") else ""), "text": v["name"], "nature": "事实",
                   "company": v.get("company") or "公司未认准", "valid": _valid(v), "source": s}
            if c["predicate"] == "product.manufacturer":  # 不建场地对象：地址照原件（目录集没写），同名几个厂区分不开
                row.update(address=v.get("address") or "原件没写", site=v.get("site") or P.SITE_UNSPLIT)
            rows.append(row)
        elif c["predicate"] == "product.ingredient":
            oid = v.get("object_id")
            # 按今天算：写入时连上的，今天认药状态变了（被撤成候选），这里也改报缺关联
            still = bool(oid) and oid in drugs and P.usable(oid, drugs[oid]["ident"])[0] == oid
            linked = v.get("link") == "linked" and still
            idn = lambda r: (drugs.get(r) or {}).get("ident") or {}  # noqa: E731
            cands = [{"ref": r, "name": drugs.get(r, {}).get("name") or r.split(":")[-1], "found_by": v.get("found_by") or "",
                      "state": v.get("candidate_state") or "", "origin": P.ORIGIN["rule"] if v.get("found_by") else P.ORIGIN["official"],
                      "skeleton": P.skeleton_state(r, idn(r))} for r in (v.get("candidate_refs") or ([oid] if oid else []))]
            row = {"section": "成分", "label": f"成分 {v['pos']}/{v['of']}" if v.get("of", 1) > 1 else "成分", "text": v["written"],
                   "en": v.get("en"), "nature": "事实", "valid": _valid(v), "source": s, "link": "已连上" if linked else "缺关联"}
            if linked:
                row.update(ref=oid, linked_name=drugs[oid]["name"], basis=v.get("basis"), origin=P.ORIGIN[P.link_origin(oid, drugs[oid]["ident"])],
                           skeleton=P.skeleton_state(oid, drugs[oid]["ident"]))
            else:
                # 没连上：有规则候选的，这一格的来路是“模型或规则判定（只是候选）”；没有候选的只剩原件写的成分名
                row["origin"] = P.ORIGIN["rule"] if v.get("found_by") else P.ORIGIN["official"]
                reason = v.get("reason") or "写入时连上的药对象，今天的认药状态变了，待重核"
                row.update(reason=reason, candidates=cands)
            rows.append(row)
    for r in rows:  # 批文、名字、属性、持有人、生产企业：目录集栏目原样
        r.setdefault("origin", P.ORIGIN["official"])
    # 原件写的公司名和已有公司对象整串相同：只当候选（“同名公司对象，待人核”），不自动连、不算认准
    same = src.orgs_named(sorted({r["text"] for r in rows if r["section"] in ("上市许可持有人", "生产企业")}))
    for r in rows:
        if r["section"] in ("上市许可持有人", "生产企业"):
            r["same_name_orgs"] = [{**o, "note": SAME_NAME_NOTE} for o in same.get(r["text"], [])]
    rows.sort(key=lambda r: SECTION_ORDER.index(r["section"]))
    brands = {P.objects.normalize_name(r["text"]) for r in rows if r["section"] == "名字" and r["label"].startswith("商品名")}
    clues = [{"text": f"库里有一个药对象叫“{b['name']}”，名字是本产品的商品名写法：按设计应归到本产品的别名，不当成分", "ref": b["object_id"],
              "nature": "线索", "note": CLUE, "origin": P.ORIGIN["rule"]} for b in src.brand_objects(ref, brands)]
    ing = [r for r in rows if r["section"] == "成分"]
    missing = [r for r in ing if r["link"] == "缺关联"]
    total = {"清单行数": len(rows), "成分": len(ing), "已连上的成分（不重复的药对象）": len({r["ref"] for r in ing if r.get("ref")}),
             "缺关联的成分": len(missing), "上市许可持有人": len({r["text"] for r in rows if r["section"] == "上市许可持有人"}),
             "生产企业": len({r["text"] for r in rows if r["section"] == "生产企业"})}
    # 分块报状态（产品 12-03）：产品靠批准文号认准；成分、公司各报各的；有缺口就不报整页“正常”
    with_cand = [r for r in missing if r.get("candidates")]
    comp = [r for r in rows if r["section"] in ("上市许可持有人", "生产企业")]
    blocks = {"产品": "产品已认准",
              "成分": ("成分都已连上" if not missing else
                       "；".join(x for x in (f"{len(with_cand)} 个有候选、待人核" if with_cand else "",
                                             f"{len(missing) - len(with_cand)} 个缺关联、没有候选" if len(missing) > len(with_cand) else "") if x)),
              "公司": ("公司没认准（有同名候选）" if any(r.get("same_name_orgs") for r in comp) else "公司没认准") if comp else "原件没写公司"}
    gaps = bool(missing) or bool(comp)  # 公司还不是正式对象：持有人、生产企业都算缺口
    status = _status("unresolved", "成分或公司还有没认准的，见各块") if gaps else _status("ok")
    statement = "按今天算；只含目录集这一条原件；公司还没认准。"
    detail = ("按今天算（业务日、所知日都是今天）。清单是这个批准文号在国家药品审评中心化学药品目录集原件里逐栏写明的内容；"
                 "成分只在同条原件英文名原样就是一个能用的药对象（对上公开药物库编号或人核过）时才算连上；拆段、去剂型、去盐这类程序规则找到的只当候选，"
                 "标“缺关联”待人核；公司还不是正式对象，持有人和生产企业照原件写的名字，"
                 "标“公司未认准”；国内没有可用的生产场地编号，生产企业只按企业名记，原件没写地址，同名企业几个厂区分不开（标“分不开”，不建场地对象）；"
                 "原件没写关系的起止日期，写“未知”；“批准日期”是目录集写的日期，不一定是首次获批。药学方向只列挂在产品层的四个，原件写明的槽位照填，"
                 "说明书、医保和集采等还没有来源的写“未知”。")
    return {**out, "rows": rows, "clues": clues, "total": total, "statement": statement, "statement_detail": detail, "status": status, "status_blocks": blocks,
            "slots": _slots(claims, smap),
            "product": {"name": obj["name"], "approval_no": obj["id_value"], "country": P.COUNTRY}}


def _slots(claims: list[dict], smap: dict) -> list[dict]:
    by = {}
    for c in claims:
        by.setdefault(c["predicate"], c)
    out = []
    for d, ss in SLOTS:
        items = []
        for name, key in ss:
            c = by.get("product.catalog_class") if key == "consistency" else by.get(key) if key else None
            value = None
            if c is not None and key == "consistency":
                value = "已通过" if CONSISTENCY_PASSED in c["value"]["text"] else None
            elif c is not None:
                value = c["value"]["text"]
            items.append({"name": name, "value": value or "未知", "source": _source(c, smap) if value else None,
                          "origin": P.ORIGIN["official"] if value else None})
        out.append({"direction": d, "slots": items})
    return out


# ── 成分.产品列表 ────────────────────────────────────────────────────────
def ingredient_products(drug_ref: str, business_date: str | None = None, known_date: str | None = None, src=None) -> dict:
    out = _shell("成分.产品列表", {"成分": drug_ref, "业务日": business_date or _today(), "所知日": known_date or _today()})
    if _refuse_dates(business_date, known_date):
        return {**out, "refused": NOT_OPEN, "statement": NOT_OPEN + "：阶段 1 只按今天的归属、今天所知算。"}
    src = src or DbSource()
    d = src.drugs([drug_ref]).get(drug_ref)
    if not d:
        return {**out, "status": _status("unresolved", "没有这个药对象"), "statement": "没有这个药对象。"}
    target, basis = P.usable(drug_ref, d["ident"])
    if target != drug_ref:
        return {**out, "status": _status("unresolved", "这个药对象还没认准成分（没对上公开药物库编号，也没人核过），产品不往它上面连"),
                "statement": "这个药对象还不能当成分用，所以不列产品；不是“零个产品”。"}
    rows = []
    for pref in src.products_of(drug_ref):
        claims = live_claims(src.claims(pref))
        mine = [c for c in claims if c["predicate"] == "product.ingredient" and c["value"].get("object_id") == drug_ref]
        if not mine:
            continue
        obj = src.object(pref) or {}
        smap = src.sources([c["version_id"] for c in claims if c.get("version_id")])
        pick = lambda pred: [c["value"] for c in claims if c["predicate"] == pred]  # noqa: E731
        ing = pick("product.ingredient")
        rows.append({"ref": pref, "name": obj.get("name") or "", "approval_no": obj.get("id_value") or "",
                     "dosage_form": "、".join(v["text"] for v in pick("product.dosage_form")) or "未知",
                     "strength": "、".join(v["text"] for v in pick("product.strength")) or "未知",
                     "holders": [v["name"] for v in pick("product.holder")], "manufacturers": [v["name"] for v in pick("product.manufacturer")],
                     "combo": len(ing) > 1, "nature": "事实", "basis": mine[0]["value"].get("basis"), "source": _source(mine[0], smap),
                     "origin": P.ORIGIN[P.link_origin(drug_ref, d["ident"]) or "public_db"]})
    rows.sort(key=lambda r: (r["name"], r["approval_no"]))
    clues = []  # 程序规则把这个药对象提成候选的产品：只当线索，不进清单、不进合计
    for pref in src.products_of(drug_ref, candidates=True):
        live = [c for c in live_claims(src.claims(pref)) if c["predicate"] == "product.ingredient" and drug_ref in (c["value"].get("candidate_refs") or [])]
        if live:
            obj = src.object(pref) or {}
            v = live[0]["value"]
            clues.append({"ref": pref, "name": obj.get("name") or "", "approval_no": obj.get("id_value") or "", "written": v.get("written"),
                          "text": f"{obj.get('name')}（{obj.get('id_value')}）的成分“{v.get('written')}”：{v.get('found_by') or '程序规则'}，待人核",
                          "nature": "线索", "note": CLUE, "origin": P.ORIGIN["rule"] if v.get("found_by") else P.ORIGIN["official"]})
    total = {"产品（批准文号）": len({r["ref"] for r in rows}), "剂型": len({r["dosage_form"] for r in rows}),
             "上市许可持有人": len({h for r in rows for h in r["holders"]}), "生产企业": len({m for r in rows for m in r["manufacturers"]}),
             "其中复方": sum(1 for r in rows if r["combo"])}
    status = _status("ok") if CATALOG_FULLY_LOADED else _status("partial", "化学药品目录集还没整批进对象册，这里只有已写入的产品，不能说只有这些")
    statement = (f"按今天算（业务日、所知日都是今天）。数的是连到这个成分的上市产品（一个批准文号算一个），只算已写入对象册的、"
                 f"来自国家药品审评中心化学药品目录集的中国批文；复方产品同时算在它的每个成分下。持有人、生产企业按原件写的名字数，公司还没认准，"
                 f"同一家写法不同会算成两家。{'' if CATALOG_FULLY_LOADED else '目录集还没整批写入，'}国外批文、说明书还没有来源。")
    return {**out, "rows": rows, "clues": clues, "total": total, "statement": statement, "status": status, "basis": basis,
            "skeleton": P.skeleton_state(drug_ref, d["ident"])}


# ── 对象页用：一个产品的一页（和对象页同一个外形，多一块 product）──────────────────
def product_page(ref: str, src=None) -> dict | None:
    t0 = time.monotonic()
    prof = product_profile(ref, src=src)
    if not prof.get("product"):
        return None
    rows = prof["rows"]
    strip = lambda s: dict(s) if s else None  # noqa: E731 -- 出处照对象页的做法带版本号（version_id、version_label）
    page_rows = [{**r, "source": strip(r.get("source"))} for r in rows]
    names = [r["text"] for r in rows if r["section"] == "名字" and r["text"] != prof["product"]["name"]]
    linked = [r for r in rows if r.get("link") == "已连上"]
    unmatched = [{"kind": "成分缺关联", "text": f"成分“{r['text']}”：{r['reason']}" + (f"（候选：{'、'.join(c['name'] for c in r['candidates'])}，待人核）" if r.get("candidates") else ""),
                  "ref": (r.get("candidates") or [{}])[0].get("ref")} for r in rows if r.get("link") == "缺关联"]
    unmatched += [{"kind": CLUE, "text": c["text"], "ref": c["ref"]} for c in prof["clues"]]
    day = next((r["text"] for r in rows if r["label"] == DATE_LABEL), None)
    src_day = next((r["source"] for r in rows if r["label"] == DATE_LABEL), None)
    # 页头只写“产品已认准”（和照原件建的）；成分、公司的状态在各自那一块里说，不出整页状态
    flags = [{"text": prof["status_blocks"]["产品"], "tone": "info"}, {"text": "照原件逐栏建的，没有用模型", "tone": "info"}]
    return {"ref": ref, "kind": P.KIND, "kind_label": "上市产品", "name": prof["product"]["name"],
            "header": {"aliases": [{"text": n} for n in names], "ids": [{"label": "批准文号", "value": prof["product"]["approval_no"]}],
                       "flags": flags, "merged": []},
            "claims": {"own": None, "about": None, "conflicts": []},
            "timeline": [{"date": day, "kind": "批准", "text": DATE_LABEL + "（不一定是首次获批）", "claim_id": 0, "source": strip(src_day), "ref": None}] if day else [],
            "links": [{"kind": "drug", "label": "成分（已连上）", "total": len({r["ref"] for r in linked}),
                       "items": [{"ref": r["ref"], "name": r["linked_name"]} for r in linked]}] if linked else [],
            "graph": None, "unmatched": unmatched,
            "product": {**{k: prof[k] for k in ("function", "version", "total", "statement", "statement_detail", "status", "status_blocks")}, "rows": page_rows,
                        "slots": [{**d, "slots": [{**x, "source": strip(x["source"]) if x["source"] else None} for x in d["slots"]]} for d in prof["slots"]],
                        "clues": prof["clues"], "approval_no": prof["product"]["approval_no"], "country": prof["product"]["country"]},
            "provenance": {"rows": len(rows), "version_unknown": provenance.unknown_count([r["source"] for r in rows if r.get("source")]),
                           "unknown_label": provenance.UNKNOWN},
            "took_ms": int((time.monotonic() - t0) * 1000)}


def products_block(drug_ref: str, src=None) -> dict | None:
    """药页上的“上市产品”一块：就是 成分.产品列表 的结果（每行出处带版本号）。"""
    got = ingredient_products(drug_ref, src=src)
    got.setdefault("clues", [])
    return got
