"""审核页改版：判之前给人看的依据面板（第一步：国别）。只读。

每个面板是 {kind, object, question, rule, sections:[...]}；每一栏 {key, title, strength, ...}，
没有资料的栏 empty=True（前端写“这一项没有资料”）；取不到（接口失败）的栏 unavailable=True，不当成“没有”。
程序初判不在面板里：initial() 单独给，前端在人选完以后才取（M69 通则 6）。
美国药监局的两份名单（回应函、召回）经 fabric 读接口取，取法可以注入（测试用）。"""
import json
import re
from datetime import datetime, timezone

import httpx
from sqlalchemy import text

from config.settings import APP
from core_engine import drug_panels
from core_engine import evidence as ev

CN_CODES = ("CN", "HK", "MO")
ORG_PREFIX = "org:registry_name:"
RULE_COUNTRY = ("内地、香港、澳门算；台湾单独列。注册在开曼等地、总部或主要营业地在中国的算。按集团看：外国集团在中国的子公司不算，"
                "中国集团在国外的子公司算。医院和高校按所在地。")
CLASS_ZH = {"INDUSTRY": "公司", "OTHER": "其他（医院、高校等混在这一类，登记库没有再分）", "NIH": "政府机构（美国国立卫生研究院）",
            "FED": "政府机构（美国联邦）", "OTHER_GOV": "政府机构", "NETWORK": "合作网络", "INDIV": "个人", "UNKNOWN": "登记库没有标"}
WEB_NOTE = "程序只存了网址，请点开看原件"


def _norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9一-鿿]+", " ", (s or "").lower()).strip()


def _sec(key, title, strength, **kw):
    return {"key": key, "title": title, "strength": strength, **kw}


# ── 美国药监局名单（经 fabric 读接口）──────────────────────────────────
def _fabric(path, *, params=None, body=None):
    with httpx.Client(base_url=APP.FABRIC_API_URL, timeout=40, headers={"Authorization": f"Bearer {APP.FABRIC_READ_TOKEN}"}) as c:
        r = c.post(path, json=body) if body is not None else c.get(path, params=params)
        r.raise_for_status()
        return r.json()


def _crl_address(item: dict) -> str:
    raw = item.get("raw_content")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    return str((raw or {}).get("company_address") or "").strip()


def fda_fetch(name: str) -> dict:
    """{crl:[{company, address, letter_date, url}], recalls:[{firm, country, state, city}]}。回应函按名字字面检索（可靠）；
    召回库太大，只能走 fabric 的近似检索，再用企业名核对，所以“没查到”不等于没有。任一接口失败抛错，由调用处标 unavailable。"""
    cutoff = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    key = _norm(name)
    crl = []
    first = (name.split(",")[0].split("(")[0]).strip()
    if len(first) >= 2:
        got = _fabric("/api/fabric/records", params={"source_id": "fda_crl", "is_demo": "false", "mode": "current", "limit": 20,
                                                     "cutoff": cutoff, "terms": first[:120]})
        for it in got.get("items", []):
            f = it.get("facts") or {}
            if _norm(f.get("company_name")) == key:
                crl.append({"company": f.get("company_name"), "address": _crl_address(it), "letter_date": f.get("letter_date"),
                            "url": it.get("source_url")})
    recalls = []
    res = _fabric("/api/fabric/search", body={"query": f"{name} recalling firm", "sources": ["fda_api_enforcement"], "top_k": 20}).get("results", [])
    for r in res:
        sec = {m.group(1): m.group(2).strip() for m in re.finditer(r"## (\w+)\n\n(.*?)(?=\n\n##|\Z)", r.get("text") or "", re.S)}
        if _norm(sec.get("recalling_firm")) == key:
            recalls.append({"firm": sec.get("recalling_firm"), "country": sec.get("country"), "state": sec.get("state"), "city": sec.get("city")})
    return {"crl": crl, "recalls": recalls}


# ── 国别 ─────────────────────────────────────────────────────────────
def _sponsor(conn, org_id: str):
    if not org_id.startswith(ORG_PREFIX):
        return None
    return conn.execute(text(
        "SELECT name_norm, name, lead_class, country, country_method, known_trials, site_trials, cn_site_trials, review_kind, reviewed_country, "
        "reviewed_evidence FROM atlas_sponsors WHERE name_norm = :n"), {"n": org_id[len(ORG_PREFIX):]}).mappings().first()


_PULL = "(SELECT max(pull_id) FROM atlas_census_pulls WHERE ok)"


def _site_countries(conn, norm: str) -> tuple[list[dict], int]:
    rows = conn.execute(text(
        f"SELECT c, count(*) FROM atlas_census_members m, jsonb_array_elements_text(m.countries) c "
        f"WHERE m.pull_id = {_PULL} AND m.lead_sponsor_norm = :n GROUP BY c ORDER BY 2 DESC, 1 LIMIT 12"), {"n": norm}).all()
    total = conn.execute(text(f"SELECT count(*) FROM atlas_census_members m WHERE m.pull_id = {_PULL} AND m.lead_sponsor_norm = :n"), {"n": norm}).scalar_one()
    return [{"country": r[0], "trials": r[1]} for r in rows], total


FDA_NONE = "这一项没有资料（在美国召回名单里按名字近似找过，没找到；没找到不等于没有）"


def country_panel(conn, org_id: str, fda=fda_fetch) -> dict:
    sp = _sponsor(conn, org_id)
    name = (sp["name"] if sp else None) or conn.execute(text("SELECT name FROM atlas_objects WHERE object_id = :o"), {"o": org_id}).scalar() or org_id
    secs = []
    cls = sp["lead_class"] if sp else None
    secs.append(_sec("class", "是公司、医院、高校还是个人", "官方栏目（登记库申办方类别）", **({"value": CLASS_ZH.get(cls, cls)} if cls else {"empty": True})))
    try:
        got = fda(name)
        recs = [{"source": "美国药监局召回名单", "country": r["country"], "state": r["state"], "city": r["city"]} for r in got["recalls"]]
        recs += [{"source": "美国药监局回应函", "address_text": c["address"] or None, "letter_date": c["letter_date"], "url": c["url"]} for c in got["crl"]]
        if recs:
            secs.append(_sec("fda", "官方名单上的企业地址", "官方栏目，强", records=recs))
        else:
            secs.append(_sec("fda", "官方名单上的企业地址", "", empty=True, note=FDA_NONE))
    except Exception:  # noqa: BLE001 取不到不当成没有
        secs.append(_sec("fda", "官方名单上的企业地址", "官方栏目，强", unavailable=True, note="暂时取不到，稍后再看"))
    if sp:
        sites, total = _site_countries(conn, sp["name_norm"])
        secs.append(_sec("sites", "它的试验在哪些国家做", "弱，仅供参考",
                         **({"countries": sites, "trials": total, "note": f"只算登记里写了试验地点的 {total} 个试验"} if sites else {"empty": True})))
        web = sp["reviewed_evidence"]
        if sp["review_kind"] == "web_search" and web:
            secs.append(_sec("web", "程序上网查的出处", "程序上网查的", links=re.findall(r"https?://\S+", web) or [web], note=WEB_NOTE))
        elif sp["review_kind"] == "model":
            secs.append(_sec("web", "程序上网查的出处", "模型判定", empty=True, note="模型判定，没有网址出处"))
    from core_engine.judgments import org_trials  # 和老师通过时算的影响、清单上的试验数是同一个数

    trials = len(org_trials(conn, [org_id]).get(org_id, []))
    secs.append(_sec("after", "判成中国以后", "程序算", trials=trials, cn_site_trials=(sp["cn_site_trials"] if sp else 0) or 0,
                     text=f"它的 {trials} 个试验会算中国申办方；老师通过后才生效，能撤。"))
    return {"kind": "country", "object": {"id": org_id, "name": name}, "question": "这家是不是中国企业？", "rule": RULE_COUNTRY, "sections": secs}


# ── 程序初判（选完才给）────────────────────────────────────────────────
def program_pick(conn, kind: str, a: str, b: str | None = None) -> dict | None:
    """{pick, how}。国别：上网查或模型判的国别（和等人核清单同一来源）；没有就 None。其他类别这一版还没有。"""
    if kind == "same_drug":  # 程序只会说“可能是同一个”（drug.possibly_same 待人核）；没有待核说法就没有初判
        if not b or not ev.pair_origin(conn, a, b):
            return None
        return {"pick": "same", "how": "程序判可能是同一个，没人核过"}
    if kind != "country":
        return None
    sp = _sponsor(conn, a)
    if sp and sp["review_kind"] in ("web_search", "model") and sp["reviewed_country"]:
        return {"pick": sp["reviewed_country"], "how": "上网查的，没人核过" if sp["review_kind"] == "web_search" else "模型判定，没人核过"}
    if sp and sp["country"] and sp["country"] != "unknown":
        return {"pick": sp["country"], "how": "模型判定，没人核过"}
    got = conn.execute(text("SELECT value->>'country' FROM atlas_claims WHERE subject_id = :o AND predicate = 'org.country' ORDER BY claim_id DESC LIMIT 1"), {"o": a}).scalar()
    return {"pick": got, "how": "模型判定，没人核过"} if got and got != "unknown" else None


def differs(kind: str, pick: dict | None, answer: str | None) -> bool:
    """人选的和初判不一致。answer 是人选的国家代码；没选国家（拿不准、依据不够）不算不一致。"""
    if kind == "same_drug":  # answer 是人选的 verdict；选了“同一个”算一致，其他算不一致
        return bool(pick and answer and answer != "same")
    if not pick or not answer or kind != "country":
        return False
    p, x = pick["pick"].upper(), answer.upper()
    return (p in CN_CODES) != (x in CN_CODES) or (p not in CN_CODES and p != x)


def panel(kind: str, a: str, b: str | None = None, engine=None) -> dict:
    from db.session import get_engine

    if kind not in ("country", "same_drug", "drug_link", "not_drug_name"):
        return {"kind": kind, "unsupported": True, "sections": []}
    if kind == "same_drug" and not b:
        raise ValueError("same_drug 要两个对象：a 和 b")
    with (engine or get_engine()).connect() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '30s'"))
        if kind == "same_drug":
            return drug_panels.same_drug_panel(conn, a, b)
        if kind == "drug_link":
            return drug_panels.drug_link_panel(conn, a)
        if kind == "not_drug_name":
            return drug_panels.not_drug_name_panel(conn, a)
        return country_panel(conn, a)


def initial(kind: str, a: str, b: str | None = None, answer: str | None = None, engine=None) -> dict:
    from db.session import get_engine

    with (engine or get_engine()).connect() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '30s'"))
        p = program_pick(conn, kind, a, b)
    if not p:
        return {"has_initial": False}
    return {"has_initial": True, **p, "differs": differs(kind, p, answer)}
