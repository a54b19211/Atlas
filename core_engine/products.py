"""
上市产品（T1-06，链一）：药的第三层。一个批准文号一个产品对象，程序照化学药品目录集原件逐栏建，不用模型。

放在哪：现有的对象册 atlas_objects 和说法表 atlas_claims，不加表。只多一种对象 kind='product'，
迁移 V072 只放宽 atlas_objects.kind 的约束（写库前要先跑）。
  对象    product:approval_cn:<批准文号>     身份 = 国家或地区（中国）+ 批准文号（全角转半角、去空格）；名字 = 原件的药品名称
  说法    method=registry；version_id = 目录集那一版；quote = 原件那一栏的原话；value.at = 原件哪一栏；value.batch = 写入批次
    product.alias          商品名、带剂型的药品名称（中、英），一栏一条——产品层别名，不当成分
    product.dosage_form    剂型                product.strength       规格
    product.approval_date  批准日期             product.is_reference   参比制剂（原件写“是/否”）
    product.catalog_class  收录类别
    product.holder         上市许可持有人 {name, company: 公司未认准, valid_from, valid_to}
    product.manufacturer   生产企业，每家一条 {name, note, address, site, ...}：国内没有可用的生产场地编号（项目经理 12-02 定），
                           只按“企业名＋批准文号”，存原件里的企业名和地址原文（目录集只有企业名一栏，地址记空、页面写“原件没写”）；
                           同名企业几个厂区分不开，照实标“分不开”，不硬拆，不建场地对象
    product.ingredient     成分，每个活性成分一条：连上了才有 object_id；连不上 link=missing，候选只放在 candidate_refs（字符串，
                           不叫 object_id，别处按“值里带编号”找关系时不会把候选当成已连）
    product.batch          写入记录 {batch, by, at, claims}（写时追加，每个产品一条）
    product.retracted / product.restored   撤回、恢复一个批次（只追加；读侧忽略被撤批次写的说法）

成分怎么连（《08》：只连“能用”的成分，不硬连）：活性成分一栏按中文分号分开；英文对照取同一条原件的“药品名称（英文）”，
单成分取整名，复方按 and / 逗号 / 斜杠拆，段数和成分数一样才按顺序逐个对，否则全部缺关联。
消歧总规矩（项目经理 12-02）：只有英文名原样（不去任何东西、不拆）就等于一个“能用”的药对象（最新认药说法是“对上了”，锚在公开药物库
编号上——含 AI 抽检通过、待老师复看的——或经人核）的名字时，才算已连上。拆段、去剂型、去盐（M61 的英文清洗）是程序规则，
规则找到的药对象只算候选：成分格标“缺关联”，写明候选是怎么找到的、候选本身认没认上，待人核。不去公开库找盐和母体的对应。
商品名永远不拿来找成分；英文名去掉剂型后就是商品名的，也不连。两个成分对到同一个药对象的，不并成一个，两个都改成缺关联。

命令（都走 scripts/atlas.sh run core_engine.products …；默认只读、只预演）：
  plan    --versions V1,V2 | --sample N --seed S --confirm-quiet   --out 预演.json    出“将要写入的行”和每类多少行，不写库
  stats   --confirm-quiet --out 统计.json                                             整个目录集过一遍程序，只出数（不写库）
  write   --plan 预演.json --by 谁 [--apply]      重算一遍和预演逐行比，一样才写；不带 --apply 只报会写几行
  retract --batch 批次 --by 谁 [--reason 理由] [--apply]     撤回一个批次：每个产品追加一条撤回说法
  restore --batch 批次 --by 谁 [--apply]                      撤销撤回
"""
import argparse
import json
import random
import re
import sys
import unicodedata
from datetime import date, datetime, timezone

from sqlalchemy import text

from core_engine import cn_generic, objects

PROGRAM = "core_engine.products v2"
SOURCE_ID = "cde_hymlj"
SOURCE_LABEL = "国家药品审评中心·化学药品目录集"
KIND, SCHEME, COUNTRY = "product", "approval_cn", "中国"
QUIET_HOLD_FILE = "/data/tmp/fabric-quiet-hold"

# 原件栏名（和 fabric 抽取器 fetch/extractors/cde.py 的栏名一致）
COL = {"name_cn": "药品名称", "name_en": "药品名称（英文）", "ingredient": "活性成分", "brand_cn": "商品名", "brand_en": "商品名（英文）",
       "dosage_form": "剂型", "strength": "规格", "is_reference": "参比制剂", "approval_no": "批准文号/注册证号", "approved_on": "批准日期",
       "holder": "上市许可持有人", "manufacturer": "生产厂商", "catalog_class": "收录类别"}
ALIAS_COLS = (("brand_cn", "商品名"), ("brand_en", "商品名（英文）"), ("name_cn", "药品名称（带剂型）"), ("name_en", "药品名称（英文，带剂型）"))
ATTR_COLS = (("dosage_form", "product.dosage_form"), ("strength", "product.strength"), ("approved_on", "product.approval_date"),
             ("is_reference", "product.is_reference"), ("catalog_class", "product.catalog_class"))
PREDICATES = ("product.alias", "product.dosage_form", "product.strength", "product.approval_date", "product.is_reference",
              "product.catalog_class", "product.holder", "product.manufacturer", "product.ingredient")
BATCH, RETRACT, RESTORE = "product.batch", "product.retracted", "product.restored"
SITE_UNSPLIT = "分不开"  # 只有企业名、没有场地编号和地址：同名企业的几个厂区分不开，不硬拆

# 来路五档（《10》第五节，靠前的优先）：每条关系、每行出处都标一档；说法里存代码，页面显示中文档名
ORIGIN = {"human": "人核过", "licensed": "授权数据", "official": "官方栏目原样", "public_db": "公开库收录", "rule": "模型或规则判定（只是候选）"}
SKELETON_IN, SKELETON_OUT, SKELETON_UNSURE = "骨架内", "骨架外", "还没认准，不知在不在底图"

NO_VALUE = re.compile(r"[\s/／\-—－–_·.。无暂]*")  # 目录集里“没有”的写法：/、----、————、无、暂无
MULTI_NO = re.compile(r"[;；,，、]")
EN_SPLIT = re.compile(r"\s*(?:,|，|/|\+|\band\b|\bwith\b|\bplus\b)\s*", re.I)
TAIL_NOTE = re.compile(r"^(?P<name>.*?\S)\s*[（(]\s*(?P<note>[^（）()]*?)\s*[）)]\s*$")
ANCHOR_OK = ("skeleton", "chembl", "ncit", "drugbank")
MISSING_REASON = {"human": "认药还在等人核，没认准", "new": "库里有这个名字，但还没认上公开药物库", "rejected_by_check": "认药时被核对规则拦下",
                  None: "库里有这个名字，还没认过"}


def real(v) -> str:
    """原件里的值照原样（只去两头空白）；“/”“----”“无”这类没有值的写法当空。"""
    s = str(v or "").strip()
    return "" if NO_VALUE.fullmatch(unicodedata.normalize("NFKC", s)) else s


def extra_of(item: dict) -> dict:
    return item.get("extra") or (item.get("facts") or {}).get("extra") or item.get("facts") or {}


def approval_numbers(raw) -> list[str]:
    s = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(raw or "")))
    return [p for p in MULTI_NO.split(s) if p]


def product_id(no: str) -> str:
    return objects.object_id(KIND, SCHEME, no)


def split_companies(raw: str) -> list[dict]:
    """生产厂商一栏：中文分号分开几家。分了几家时，每家结尾括号里的是分工（制剂生产、辐照灭菌）；只有一家时整栏就是名字
    （名字里本来就可能带括号，如“新华制药（高密）有限公司”）。中文名去掉中间的空格。"""
    parts = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"[;；]", raw or "") if real(p)]
    out = []
    for part in parts:
        m = TAIL_NOTE.match(part) if len(parts) > 1 else None
        name = m["name"] if m else part
        if re.search(r"[一-鿿]", name):
            name = re.sub(r"\s+", "", name)
        out.append({"name": name, "note": m["note"].strip() if m else None})
    return out


def en_parts(name_en: str, n: int) -> list[str] | None:
    """英文对照名拆成和成分一样多的段；拆不齐返回 None（不猜哪段对哪个）。"""
    s = re.sub(r"[(\[（][^)\]）]*[)\]）]", " ", real(name_en)).strip()
    if not s or n < 1:
        return None
    if n == 1:
        return [s]
    parts = [p.strip() for p in EN_SPLIT.split(s) if p and p.strip()]
    return parts if len(parts) == n else None


def brand_keys(extra: dict) -> set[str]:
    return {k for k in (objects.normalize_name(real(extra.get("brand_en"))), objects.normalize_name(real(extra.get("brand_cn")))) if k}


def link_origin(oid: str, ident: dict) -> str | None:
    """已连上的药对象，这条关系的来路：人核过 / 公开库收录。"""
    st = ident.get(oid) or {}
    if st.get("method") == "reviewed":
        return "human"
    return "public_db" if usable(oid, ident)[0] else None


def skeleton_state(oid: str, ident: dict) -> str | None:
    """这个药对象在不在底图（OptimusKG）里（《10》：底图里没有的药标“骨架外”）。认药没认准的不下结论。"""
    st = ident.get(oid)
    if not st:
        return None
    a = st.get("anchor") or {}
    if a.get("type") == "object" and a.get("object_id") in ident and a.get("object_id") != oid:
        return skeleton_state(a["object_id"], {k: v for k, v in ident.items() if k != oid})
    if a.get("type") == "skeleton":
        return SKELETON_IN
    if st.get("status") == "new" or a.get("type") in ("ncit", "chembl", "drugbank", "new"):
        return SKELETON_OUT
    return SKELETON_UNSURE


# ── 认药状态 → 能不能用 ───────────────────────────────────────────────
def usable(oid: str, ident: dict, hop: int = 0) -> tuple[str | None, str | None]:
    """(连到的药对象, 依据)；不能用返回 (None, None)。ident：药对象 → {status, anchor, method, audit}。"""
    st = ident.get(oid)
    if not st or st.get("status") != "matched":
        return None, None
    a = st.get("anchor") or {}
    if st.get("method") == "reviewed":
        return oid, "人核过"
    if a.get("type") in ANCHOR_OK:
        code = a.get("id_value") or a.get("code") or a.get("chembl_id") or (a.get("node_ids") or [""])[0]
        return oid, f"对上公开药物库编号 {code}" + ("（AI 抽检通过、待老师复看）" if st.get("audit") else "")
    if a.get("type") == "object" and a.get("object_id") and hop == 0:
        target, basis = usable(a["object_id"], ident, 1)
        return (target, f"按规则并到同一个药，{basis}") if target else (None, None)
    return None, None


def link_ingredient(written: str, en: str | None, ident: dict, brands: set[str], whole: bool = True) -> dict:
    """whole：en 就是原件“药品名称（英文）”整栏（单成分）；复方拆出来的段 whole=False。"""
    if not en:
        return {"link": "missing", "reason": "英文名拆不成和成分一样多的几段，没法逐个对", "candidate_refs": []}
    raw_key = objects.normalize_name(en)  # 只统一大小写和标点，不去任何词
    if raw_key in brands:
        return {"link": "missing", "reason": "英文名就是商品名，商品名不当成分", "candidate_refs": []}
    if whole:
        raw_oid = objects.object_id("drug", "name", raw_key)
        target, basis = usable(raw_oid, ident)
        if target == raw_oid:
            return {"link": "linked", "object_id": target, "basis": f"同条原件英文名原样对上；{basis}"}
    key = cn_generic.en_info(en)["key"]
    if not key:
        return {"link": "missing", "reason": "英文名去掉剂型、盐以后是空的", "candidate_refs": []}
    oid = objects.object_id("drug", "name", key)
    if key in brands:
        return {"link": "missing", "reason": "英文名去掉剂型后是商品名，商品名不当成分", "candidate_refs": [oid] if oid in ident else []}
    if oid not in ident:
        return {"link": "missing", "reason": "库里没有对得上的药对象", "candidate_refs": []}
    how = ([] if whole else ["按“and”拆段"]) + (["去剂型/去盐"] if key != raw_key else [])
    target, basis = usable(oid, ident)
    state = f"这个药对象{basis}" if target else MISSING_REASON.get((ident[oid] or {}).get("status"), "还没认上")
    if not how:  # 英文名原样对上了药对象，但这个药对象自己还没认准：不是规则候选，归“其他原因”
        return {"link": "missing", "reason": f"英文名原样对上的药对象还没认准（{state}）", "candidate_refs": [oid]}
    found_by = "同条原件英文名" + "、".join(how) + "后对上"
    return {"link": "missing", "reason": "程序规则找到的只算候选，待人核" if target else f"候选{state}", "candidate_refs": [oid],
            "found_by": found_by, "candidate_state": state}


def ingredient_slots(extra: dict, ident: dict) -> list[dict]:
    """活性成分一栏 → 每个成分一格。复方是几格就几格，不并成一个；商品名、剂型写法不会进来（只读活性成分一栏）。"""
    raw = real(extra.get("ingredient"))
    cn = [real(p) for p in (extra.get("ingredients") or re.split(r"[;；]", raw)) if real(p)]
    parts = en_parts(extra.get("name_en"), len(cn))
    brands = brand_keys(extra)
    slots = []
    for i, c in enumerate(cn):
        en = parts[i] if parts else None
        slots.append({"written": c, "en": en, "pos": i + 1, "of": len(cn), **link_ingredient(c, en, ident, brands, whole=len(cn) == 1)})
    seen: dict = {}
    for s in slots:
        if s["link"] == "linked":
            seen.setdefault(s["object_id"], []).append(s)
    for oid, same in seen.items():
        if len(same) > 1:  # 门冬氨酸钾、门冬氨酸镁都对到 aspartate：不并，都改成缺关联
            for s in same:
                s.update(link="missing", reason="和同一产品的另一个成分对到了同一个药对象，不并，待人核", candidate_refs=[oid])
                s.pop("object_id", None)
                s.pop("basis", None)
    return slots


def candidate_oids(extra: dict) -> list[str]:
    """预演前要查认药状态的药对象（每个英文段的名字键）。"""
    cn = [p for p in (extra.get("ingredients") or re.split(r"[;；]", real(extra.get("ingredient")))) if real(p)]
    out = []
    for en in en_parts(extra.get("name_en"), len(cn)) or []:
        for key in (objects.normalize_name(en), cn_generic.en_info(en)["key"]):
            if key:
                out.append(objects.object_id("drug", "name", key))
    return out


# ── 一条原件 → 一个产品的行（纯函数，不连库）─────────────────────────────
def plan_record(item: dict, ident: dict, batch: str) -> dict:
    """{"object", "claims", "skip"}。skip 不为空时 object、claims 是空的。"""
    e = extra_of(item)
    vid = item.get("version_id")
    nos = approval_numbers(e.get("approval_no"))
    rec = {"record": item.get("source_record_id"), "version_id": vid}
    if not nos:
        return {**rec, "skip": "原件没写批准文号", "object": None, "claims": []}
    if len(nos) > 1:
        return {**rec, "skip": f"一条原件写了 {len(nos)} 个批准文号，先不拆，进人核", "object": None, "claims": []}
    name = real(e.get("name_cn")) or real(item.get("title"))
    if not name:
        return {**rec, "skip": "原件没写药品名称", "object": None, "claims": []}
    oid = product_id(nos[0])
    pub = item.get("source_published_at")
    source_date = (pub.get("value") if isinstance(pub, dict) else pub) or None

    def claim(pred: str, value: dict, col: str, raw: str, event_date=None) -> dict:
        value = {"origin": "official", **value}  # 目录集栏目原样；成分格的来路在 ingredient_slots 里另定
        return {"subject_id": oid, "predicate": pred, "value": {**value, "at": COL[col], "batch": batch}, "method": "registry",
                "version_id": vid, "quote": f"{COL[col]}：{raw}", "event_date": event_date, "source_date": source_date}

    claims = []
    for col, kind in ALIAS_COLS:
        if real(e.get(col)):
            claims.append(claim("product.alias", {"text": real(e[col]), "kind": kind}, col, e[col]))
    for col, pred in ATTR_COLS:
        if real(e.get(col)):
            claims.append(claim(pred, {"text": real(e[col])}, col, e[col], real(e[col]) if col == "approved_on" else None))
    unknown = {"company": "公司未认准", "valid_from": None, "valid_to": None}
    for i, h in enumerate(split_companies(e.get("holder") or "")):
        claims.append(claim("product.holder", {"name": h["name"], "note": h["note"], "role": "上市许可持有人", "pos": i + 1, **unknown}, "holder", e["holder"]))
    for i, m in enumerate(split_companies(e.get("manufacturer") or "")):
        claims.append(claim("product.manufacturer", {"name": m["name"], "note": m["note"], "role": "生产企业", "pos": i + 1, "address": None,
                                                     "site": SITE_UNSPLIT, **unknown},
                            "manufacturer", e["manufacturer"]))
    for s in ingredient_slots(e, ident):
        ref = s.get("object_id") or (s.get("candidate_refs") or [None])[0]
        s["origin"] = (link_origin(s["object_id"], ident) if s["link"] == "linked" else "rule" if s.get("found_by") else "official")
        s["skeleton"] = skeleton_state(ref, ident) if ref else None
        claims.append(claim("product.ingredient", {**s, "valid_from": None, "valid_to": None}, "ingredient", e.get("ingredient") or s["written"]))
    obj = {"object_id": oid, "kind": KIND, "id_scheme": SCHEME, "id_value": nos[0], "name": name}
    return {**rec, "skip": None, "object": obj, "claims": claims, "approval_no": nos[0], "url": item.get("source_url"), "title": item.get("title")}


def merge_plans(plans: list[dict]) -> dict:
    """同一个批准文号出现在两条原件里：并到一个产品对象上，说法各带各的版本；一模一样的说法只留一条。"""
    objs, claims, skipped, seen = {}, [], [], set()
    for p in plans:
        if p["skip"]:
            skipped.append({"record": p["record"], "version_id": p["version_id"], "reason": p["skip"]})
            continue
        objs.setdefault(p["object"]["object_id"], p["object"])
        for c in p["claims"]:
            key = (c["subject_id"], c["predicate"], json.dumps(c["value"], ensure_ascii=False, sort_keys=True), c["version_id"])
            if key not in seen:
                seen.add(key)
                claims.append(c)
    return {"objects": list(objs.values()), "claims": claims, "skipped": skipped}


def count_rows(plan: dict) -> dict:
    by_pred: dict = {}
    for c in plan["claims"]:
        by_pred[c["predicate"]] = by_pred.get(c["predicate"], 0) + 1
    three = ingredient_three_way(plan["claims"])
    n_obj = len(plan["objects"])
    return {"对象表（上市产品）": n_obj, "说法表": dict(sorted(by_pred.items())), "说法表（写入记录，写时每个产品一条）": n_obj,
            "成分格（三分）": three, "跳过的原件": len(plan["skipped"]), "合计要写的行": n_obj + len(plan["claims"]) + n_obj}


def ingredient_three_way(claims: list[dict]) -> dict:
    """成分格三分法（产品 12-02 定）：①按规矩真连上的；②规则给出候选的（拆段、去剂型、去盐对上）；③库里没有的和其他原因（单列每种原因）。"""
    out = {"①按规矩真连上": 0, "②规则给出候选（不算连上）": 0, "③库里没有或其他原因": 0, "③分原因": {}}
    for c in claims:
        if c["predicate"] != "product.ingredient":
            continue
        v = c["value"]
        if v["link"] == "linked":
            out["①按规矩真连上"] += 1
        elif v.get("found_by"):
            out["②规则给出候选（不算连上）"] += 1
        else:
            out["③库里没有或其他原因"] += 1
            out["③分原因"][v["reason"]] = out["③分原因"].get(v["reason"], 0) + 1
    out["合计"] = out["①按规矩真连上"] + out["②规则给出候选（不算连上）"] + out["③库里没有或其他原因"]
    return out


# ── 读库（只读）────────────────────────────────────────────────────────
def load_identity(conn, oids: list[str]) -> dict:
    """药对象 → 最新认药说法的 {status, anchor, method, audit}；anchor 是“并到另一个对象”的，把那个对象也取来。"""
    out: dict = {}
    want = list(dict.fromkeys(o for o in oids if o))
    for _ in range(2):
        if not want:
            break
        rows = conn.execute(text("SELECT DISTINCT ON (subject_id) subject_id, method, value FROM atlas_claims WHERE predicate = 'drug.identity' "
                                 "AND subject_id = ANY(:o) ORDER BY subject_id, claim_id DESC"), {"o": want}).all()
        have = {r[0] for r in conn.execute(text("SELECT object_id FROM atlas_objects WHERE object_id = ANY(:o)"), {"o": want})}
        for o in have:
            out.setdefault(o, {"status": None})
        for s, m, v in rows:
            v = v or {}
            out[s] = {"status": v.get("status"), "anchor": v.get("anchor") or {}, "method": m, "audit": bool(v.get("audit"))}
        want = [v["anchor"]["object_id"] for v in out.values() if (v.get("anchor") or {}).get("type") == "object"
                and v["anchor"].get("object_id") not in out]
    return out


def brand_objects(conn, keys: set[str]) -> list[dict]:
    """名字就是商品名、或商品名后面接剂型剂量的药对象（如“Lynparza® tablets 150 mg”）：按《08》应归产品别名，这里只当线索列出。"""
    out = []
    for k in sorted(k for k in keys if len(k) >= 4 and re.fullmatch(r"[a-z0-9 ]+", k)):
        for oid, name in conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE kind = 'drug' AND id_scheme = 'name' "
                                           "AND (id_value = :k OR id_value LIKE :p) ORDER BY object_id LIMIT 20"), {"k": k, "p": k + " %"}):
            out.append({"object_id": oid, "name": name or oid.split(":")[-1], "brand": k})
    return out


def kind_allows_product(conn) -> bool:
    d = conn.execute(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'atlas_objects_kind_check'")).scalar()
    return bool(d) and "'product'" in d


# ── 取原件（走 fabric 本机读接口，不直连 fabric 库）──────────────────────────
def read_versions(version_ids: list[str], fetch=None) -> list[dict]:
    fetch = fetch or objects.fetch_versions
    items, missing = fetch(list(dict.fromkeys(version_ids)))
    if missing:
        raise SystemExit(f"fabric 里没有这些版本：{len(missing)} 个")
    bad = [i.get("version_id") for i in items if i.get("source_id") != SOURCE_ID]
    if bad:
        raise SystemExit(f"不是化学药品目录集的版本：{len(bad)} 个")
    return items


def read_catalog(confirm: bool, records=None) -> list[dict]:
    from pathlib import Path

    if not confirm:
        raise SystemExit("读整个目录集要 --confirm-quiet（确认不在 fabric 写库时段）")
    if Path(QUIET_HOLD_FILE).exists():
        raise SystemExit("禁读标记文件在，先不读 fabric")
    if records is None:
        from core_engine.census import iter_fabric_records as records
    return [{**i, "source_id": i.get("source_id") or SOURCE_ID}
            for i in records(datetime.now(timezone.utc).isoformat(), source_id=SOURCE_ID)]


def build_plan(items: list[dict], ident: dict, batch: str) -> dict:
    plan = merge_plans([plan_record(i, ident, batch) for i in items])
    return {**plan, "counts": count_rows(plan)}


def new_batch() -> str:
    return "T1-06-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")


def context_for(conn, plan: dict, items: list[dict], ident: dict) -> dict:
    """预演文件里带上页面要用的旁证：药对象的名字、原件网址标题、写成商品名的药对象。只为本地看小样，写库不用它。"""
    drugs = set()
    for c in plan["claims"]:
        if c["predicate"] == "product.ingredient":
            drugs.update(([c["value"]["object_id"]] if c["value"].get("object_id") else []) + c["value"].get("candidate_refs", []))
    names = dict(conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:o)"), {"o": list(drugs)}).all()) if drugs else {}
    by_vid = {i["version_id"]: i for i in items}
    brands = {}
    for p in plan["objects"]:
        keys = set()
        for c in plan["claims"]:
            if c["subject_id"] == p["object_id"] and c["predicate"] == "product.alias" and c["value"]["kind"].startswith("商品名"):
                keys.add(objects.normalize_name(c["value"]["text"]))
        brands[p["object_id"]] = brand_objects(conn, keys)
    return {"drugs": {o: {"name": names.get(o, o.split(":")[-1]), **{k: v for k, v in (ident.get(o) or {}).items() if k in ("status", "audit", "method")},
                          "anchor_type": ((ident.get(o) or {}).get("anchor") or {}).get("type")} for o in drugs},
            "sources": {v: {"title": i.get("title") or "", "url": i.get("source_url"), "published_at": (i.get("source_published_at") or {}).get("value")
                            if isinstance(i.get("source_published_at"), dict) else i.get("source_published_at"), "first_seen_at": i.get("first_seen_at")}
                        for v, i in by_vid.items()},
            "brand_objects": brands}


def plan_cmd(engine, items: list[dict], batch: str, with_context: bool = True) -> dict:
    oids = [o for i in items for o in candidate_oids(extra_of(i))]
    with engine.connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text("SET LOCAL statement_timeout = '60s'"))
        ident = load_identity(conn, oids)
        plan = build_plan(items, ident, batch)
        ctx = context_for(conn, plan, items, ident) if with_context else {}
    return {"batch": batch, "program": PROGRAM, "made_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "source": SOURCE_LABEL,
            "version_ids": [i["version_id"] for i in items], **plan, "context": ctx}


def canon_rows(plan: dict) -> list[str]:
    rows = [json.dumps({"o": o}, ensure_ascii=False, sort_keys=True) for o in plan["objects"]]
    rows += [json.dumps({"c": c}, ensure_ascii=False, sort_keys=True, default=str) for c in plan["claims"]]
    return sorted(rows)


def append_if_new(conn, claim: dict) -> bool:
    """同一产品同一种说法可以有几条不同值的（几家生产企业、几个成分）；值完全相同的不再追加。"""
    if conn.execute(text("SELECT 1 FROM atlas_claims WHERE subject_id = :s AND predicate = :p AND value = CAST(:v AS jsonb) LIMIT 1"),
                    {"s": claim["subject_id"], "p": claim["predicate"], "v": json.dumps(claim["value"], ensure_ascii=False)}).first():
        return False
    conn.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method, version_id, quote, event_date, source_date) "
                      "VALUES (:subject_id, :predicate, CAST(:value AS jsonb), :method, :version_id, :quote, CAST(:event_date AS date), CAST(:source_date AS date))"),
                 {**claim, "value": json.dumps(claim["value"], ensure_ascii=False)})
    return True


def write_cmd(engine, plan_file: dict, by: str, apply: bool, fetch=None) -> dict:
    """按预演文件写：先重读那几版原件、重算一遍，和预演逐行一样才写（认药状态变了就停，重新预演给人看）。"""
    items = read_versions(plan_file["version_ids"], fetch)
    again = plan_cmd(engine, items, plan_file["batch"], with_context=False)
    if canon_rows(again) != canon_rows(plan_file):
        return {"error": "重算的结果和预演文件不一样（原件或认药状态变了），没有写；请重新预演给人看"}
    out = {"batch": plan_file["batch"], "counts": again["counts"], "apply": apply}
    if not apply:
        return {**out, "note": "没带 --apply，只核对了预演，没有写"}
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '60s'"))
        if not kind_allows_product(conn):
            return {"error": "对象表还不认“上市产品”这一类：先跑迁移 V072（scripts/atlas.sh run migration.migrate）"}
        n_obj = n_claim = 0
        for o in again["objects"]:
            if not conn.execute(text("SELECT 1 FROM atlas_objects WHERE object_id = :o"), {"o": o["object_id"]}).first():
                objects._upsert_object(conn, o)
                n_obj += 1
        for c in again["claims"]:
            n_claim += append_if_new(conn, c)
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for o in again["objects"]:
            n = sum(1 for c in again["claims"] if c["subject_id"] == o["object_id"])
            n_claim += append_if_new(conn, {"subject_id": o["object_id"], "predicate": BATCH, "method": "registry", "version_id": None,
                                            "quote": "", "event_date": None, "source_date": None,
                                            "value": {"batch": plan_file["batch"], "by": by, "at": at, "claims": n, "program": PROGRAM}})
    return {**out, "objects_added": n_obj, "claims_added": n_claim}


def batch_subjects(conn, batch: str) -> list[str]:
    return [r[0] for r in conn.execute(text("SELECT DISTINCT subject_id FROM atlas_claims WHERE predicate = ANY(:p) AND value->>'batch' = :b"),
                                       {"p": list(PREDICATES) + [BATCH], "b": batch})]


def retract_cmd(engine, batch: str, by: str, apply: bool, reason: str = "", restore: bool = False) -> dict:
    """撤回（或恢复）一个批次：每个产品追加一条说法。读侧（产品.档案、成分.产品列表、对象页）从此不再用这一批写的说法。"""
    pred = RESTORE if restore else RETRACT
    with (engine.begin() if apply else engine.connect()) as conn:
        subjects = batch_subjects(conn, batch)
        if apply:
            at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            for s in subjects:
                objects.append_claim(conn, {"subject_id": s, "predicate": pred, "method": "registry", "version_id": None, "quote": "",
                                            "value": {"batch": batch, "by": by, "at": at, "reason": reason}})
    return {"batch": batch, "action": "恢复" if restore else "撤回", "products": len(subjects), "claims_to_add": len(subjects), "apply": apply}


def main(argv=None) -> int:
    from db.session import get_engine

    ap = argparse.ArgumentParser(prog="python -m core_engine.products")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--versions", help="逗号分开的目录集版本号")
    p.add_argument("--sample", type=int, help="从整个目录集随机抽 N 条（不取前 N 条）")
    p.add_argument("--seed", type=int, default=20261202)
    p.add_argument("--confirm-quiet", action="store_true")
    p.add_argument("--batch")
    p.add_argument("--out", required=True)
    s = sub.add_parser("stats")
    s.add_argument("--confirm-quiet", action="store_true")
    s.add_argument("--out", required=True)
    w = sub.add_parser("write")
    w.add_argument("--plan", required=True)
    w.add_argument("--by", required=True)
    w.add_argument("--apply", action="store_true")
    for name in ("retract", "restore"):
        r = sub.add_parser(name)
        r.add_argument("--batch", required=True)
        r.add_argument("--by", required=True)
        r.add_argument("--reason", default="")
        r.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    engine = get_engine()
    if a.cmd == "plan":
        if bool(a.versions) == bool(a.sample):
            ap.error("--versions 和 --sample 二选一")
        if a.versions:
            items = read_versions([v.strip() for v in a.versions.split(",") if v.strip()])
        else:
            pool = read_catalog(a.confirm_quiet)
            items = random.Random(a.seed).sample(pool, min(a.sample, len(pool)))
        out = plan_cmd(engine, items, a.batch or new_batch())
        out["picked_by"] = {"versions": a.versions, "sample": a.sample, "seed": a.seed if a.sample else None}
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1, default=str)
        print(json.dumps({"batch": out["batch"], "counts": out["counts"], "out": a.out}, ensure_ascii=False))
    elif a.cmd == "stats":
        items = read_catalog(a.confirm_quiet)
        out = plan_cmd(engine, items, "stats-only", with_context=False)
        reasons: dict = {}
        for sk in out["skipped"]:
            reasons[sk["reason"].split("，")[0]] = reasons.get(sk["reason"].split("，")[0], 0) + 1
        cand: dict = {}
        for c in out["claims"]:
            if c["predicate"] == "product.ingredient" and c["value"].get("found_by"):
                k = f'{c["value"]["found_by"]}；{c["value"]["reason"]}'
                cand[k] = cand.get(k, 0) + 1
        summary = {"records": len(items), "counts": out["counts"], "skipped_by_reason": reasons, "candidates_by_how": cand}
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=1)
        print(json.dumps(summary, ensure_ascii=False))
    elif a.cmd == "write":
        with open(a.plan, encoding="utf-8") as f:
            print(json.dumps(write_cmd(engine, json.load(f), a.by, a.apply), ensure_ascii=False))
    else:
        print(json.dumps(retract_cmd(engine, a.batch, a.by, a.apply, a.reason, restore=a.cmd == "restore"), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
