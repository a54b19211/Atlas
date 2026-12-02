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


# ── 公司自己怎么说：fabric 已采的美国证监会披露原件（8-K、10-Q、10-K、20-F）封面，只读、只摘原话，不让模型猜 ──────────
SEC_SOURCES = (("sec_8k", 100), ("sec_filings", 5))  # 8-K 小、封面齐；定期报告大，只在 8-K 里没找到这家时再取几份
NOT_FOUND = "原件里没找到"
SELF_STRENGTH = "公司披露原件（美国证监会），强"
SELF_NONE = "在已采的美国证监会披露原件里按名字找过，没找到这家；港股、A 股的披露原件现在还摘不出这几栏"
_SELF_CACHE: dict[str, tuple[float, list]] = {}
_LABEL = re.compile(r"^\(.*\)$|^\(.*\)\s*\|")  # 封面上括号里的栏名
_NUMBERISH = re.compile(r"^[\d\s|\-.]+$")  # 委员会档案号、税号、邮编
_PHONE = re.compile(r"^[+\d()\-\s.]{7,}$")  # 电话不上页面
_SUFFIX = re.compile(r"\b(?:ltd|limited|inc|incorporated|corp|corporation|co|company|plc|ag|sa|nv|se|llc|lp)\b\.?", re.I)


def org_key(name: str | None) -> str:
    """比名字用：小写、去标点和公司后缀（BEIGENE, LTD. → beigene）。"""
    return " ".join(_SUFFIX.sub(" ", _norm(name)).split())


def _paras(text_: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text_[:30000]) if p.strip()]


def _find(paras: list[str], pat: str) -> int:
    rx = re.compile(pat, re.I)
    return next((i for i, p in enumerate(paras) if rx.search(p) and p.lstrip().startswith(("(", "Name of", "Title of"))), -1)


def cover(text_: str) -> dict:
    """封面上公司自己写的几栏（原话，找不到的不给）：name 登记全名、juris 注册地、address 主要营业地（去掉电话）、
    exchanges 上市的交易所、former 旧名或旧址（写 Not Applicable 之类的算没有）。纯函数。"""
    ps = _paras(text_)
    out: dict = {}
    i = _find(ps, r"exact name of (?:the )?registrant")
    if i > 0:
        out["name"] = ps[i - 1].split(" | ")[0].strip()
    j = _find(ps, r"jurisdiction of\s+incorporation")
    if j > 0:
        for p in reversed(ps[max(i + 1, 0) if i >= 0 else 0:j]):
            cell = p.split(" | ")[0].strip()
            if cell and not _LABEL.match(p) and not _NUMBERISH.match(cell) and cell.upper() not in ("N/A", "NOT APPLICABLE"):
                out["juris"] = cell
                break
    k = _find(ps, r"address.{0,120}principal\s+executive\s+office")
    if k > 0:
        lines = []
        for p in reversed(ps[max(k - 8, 0):k]):
            if _LABEL.match(p) or (lines and _NUMBERISH.match(p) and not re.search(r"\d{4,}", p)):
                break
            if _PHONE.match(p) or re.match(r"^\(?registrant", p, re.I):
                continue
            lines.insert(0, " | ".join(c for c in p.split(" | ") if not _PHONE.match(c.strip())))
        if lines:
            out["address"] = "，".join(x for x in lines if x)
    h = _find(ps, r"name of each exchange on which registered")
    if h >= 0:
        ex = []
        for p in ps[h:h + 14]:
            if re.match(r"(?i)indicate by check|securities registered pursuant to section 12\(g\)", p):
                break
            for c in p.split(" | "):
                c = c.strip(" *")
                if re.search(r"(?i)exchange|market|nasdaq|nyse", c) and len(c) < 80 and not re.search(r"(?i)name of each exchange", c) and c not in ex:
                    ex.append(c)
        if ex:
            out["exchanges"] = ex
    f = _find(ps, r"former name or former address")
    if f > 0 and not _LABEL.match(ps[f - 1]):
        v = ps[f - 1].strip()
        if not re.fullmatch(r"(?i)(not applicable|n/?a|none|\(?not applicable\)?)\.?", v) and not _PHONE.match(v):
            out["former"] = v
    return out


def sec_fetch(name: str) -> list[dict]:
    """按名字在 fabric 已采的美国证监会披露原件里找：[{title, url, date, text, cik}]。只读；同一个名字一小时内不重取。"""
    import time

    key = org_key(name)
    hit = _SELF_CACHE.get(key)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    cutoff = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = []
    for src, limit in SEC_SOURCES:
        if src == "sec_filings" and any(cover(r["text"]).get("juris") for r in match_records(name, out)):
            break
        got = _fabric("/api/fabric/records", params={"source_id": src, "is_demo": "false", "mode": "current", "limit": limit, "cutoff": cutoff,
                                                     "terms": name[:120]})
        for it in got.get("items", []):
            ex = ((it.get("facts") or {}).get("extra") or {})
            pub = it.get("source_published_at") or {}
            out.append({"title": it.get("title") or "", "url": it.get("source_url"), "date": ex.get("filingDate") or (pub.get("value") if isinstance(pub, dict) else None),
                        "text": it.get("clean_text") or "", "cik": str(ex.get("cik") or ""), "company": ex.get("company") or "", "form": ex.get("form") or ""})
    if len(_SELF_CACHE) > 2000:
        _SELF_CACHE.clear()
    _SELF_CACHE[key] = (time.time(), out)
    return out


def match_records(name: str, records: list[dict]) -> list[dict]:
    """这家公司自己的原件：封面全名或美国证监会现用名去掉后缀以后和名字相同的，再加同一个美国证监会登记号下的其他原件。纯函数。"""
    key = org_key(name)
    if not key:
        return []
    ciks = {r["cik"] for r in records if r.get("cik") and key in (org_key(cover(r["text"]).get("name")), org_key(r.get("company")))}
    return sorted((r for r in records if r.get("cik") in ciks), key=lambda r: r.get("date") or "")


def _src(r: dict) -> dict:
    return {"url": r.get("url"), "date": r.get("date"), "form": r.get("form") or r.get("title", "").split(" ")[-1][:20]}


def _same_key(key: str, v: str):
    """前后两份比的时候怎么算“一样”：名字去后缀；地址只比三个字母以上的词（门牌号、邮编、排版不同不算变了）。"""
    if key == "name":
        return org_key(v)
    if key == "address":
        return frozenset(re.findall(r"[a-z]{3,}", _norm(v)))
    return _norm(v)


def self_report(name: str, records: list[dict]) -> dict:
    """“公司自己怎么说”一栏（纯函数）：注册地、主要营业地、上市地取最新一份写了的原件的原话；改名、迁址比前后几份原件的封面得出，
    也收封面上“旧名或旧址”那一栏。找不到的写“原件里没找到”。names 是这家在原件里用过的全部名字（给“名字相近”用）。"""
    mine = match_records(name, records)
    if not mine:
        return {"section": _sec("self", "公司自己怎么说", SELF_STRENGTH, empty=True, note=SELF_NONE), "names": []}
    covers = [(r, cover(r["text"])) for r in mine]
    facts = []
    for key, label in (("juris", "注册地"), ("address", "主要营业地"), ("exchanges", "上市地")):
        got = next(((r, c) for r, c in reversed(covers) if c.get(key)), None)
        if got:
            v = got[1][key]
            facts.append({"label": label, "value": "；".join(v) if isinstance(v, list) else v, **_src(got[0])})
        else:
            facts.append({"label": label, "value": NOT_FOUND, "missing": True})
    changes, prev = [], None
    for r, c in covers:
        if prev:
            for key, what in (("name", "改名"), ("juris", "注册地变了"), ("address", "主要营业地变了")):
                a, b = prev[1].get(key), c.get(key)
                if a and b and _same_key(key, a) != _same_key(key, b):
                    changes.append({"label": what, "value": f"{prev[0].get('date') or '前一份'} 的原件写「{a}」，{r.get('date') or '后一份'} 的原件写「{b}」", **_src(r)})
        if c.get("former"):
            changes.append({"label": "封面上的旧名或旧址", "value": c["former"], **_src(r)})
        if c.get("name") or c.get("juris") or c.get("address"):
            prev = (r, c)
    seen, uniq = set(), []
    for x in changes:
        if (x["label"], x["value"].split("写")[-1]) not in seen:
            seen.add((x["label"], x["value"].split("写")[-1]))
            uniq.append(x)
    if not uniq:
        uniq = [{"label": "改名、迁址", "value": NOT_FOUND, "missing": True}]
    names = []
    for r, c in covers:
        for n in (c.get("name"), r.get("company")):
            if n and org_key(n) not in {org_key(x) for x in names}:
                names.append(n)
    note = f"摘自 {len(mine)} 份原件的封面（{mine[0].get('date') or '?'} 到 {mine[-1].get('date') or '?'}），原话照抄，不是程序判断"
    return {"section": _sec("self", "公司自己怎么说", SELF_STRENGTH, facts=facts, changes=uniq[:6], note=note), "names": names}


_COMMON = {"china", "chinese", "shanghai", "beijing", "jiangsu", "zhejiang", "guangzhou", "shenzhen", "sichuan", "hospital", "university",
           "medical", "pharmaceutical", "pharmaceuticals", "pharma", "biotech", "biotechnology", "national", "first", "peking", "affiliated",
           "the", "people", "hong", "kong", "taiwan", "general", "center", "centre", "institute", "health", "group", "holdings"}
PENDING_SQL = "((s.needs_review AND s.reviewed_at IS NULL) OR s.review_kind IN ('web_search', 'model'))"


def similar_orgs(conn, org_id: str, name: str, sec_names: list[str]) -> list[dict]:
    """名字相近、可能是同一家的其他申办方（只并排给人看，不自动并）：①同一个美国证监会登记号下用过的别的名字（原件为证）；
    ②名字头一个词相同（头一个词够长、不是地名和行业通用词）。in_review＝它也在等人核的国别清单里。"""
    own = org_id[len(ORG_PREFIX):] if org_id.startswith(ORG_PREFIX) else _norm(name)
    by_sec = {org_key(n): n for n in sec_names if org_key(n) and org_key(n) != org_key(name)}
    first = own.split()[0] if own.split() else ""
    own_sec = next((n for n in sec_names if org_key(n) == org_key(name)), name)
    rows = conn.execute(text(
        f"SELECT s.name_norm, s.name, s.known_trials, {PENDING_SQL} AS in_review FROM atlas_sponsors s "
        "WHERE s.name_norm <> :own AND (s.name_norm = ANY(:keys) OR (:first <> '' AND (s.name_norm = :first OR s.name_norm LIKE :pre))) "
        "ORDER BY s.known_trials DESC NULLS LAST LIMIT 12"),
        {"own": own, "keys": list(by_sec), "first": first if len(first) >= 5 and first not in _COMMON else "", "pre": f"{first} %"}).mappings().all()
    out = []
    for r in rows:
        sec_name = by_sec.get(org_key(r["name"])) or by_sec.get(r["name_norm"])
        why = (f"美国证监会同一个登记号下的原件先后用过「{own_sec}」和「{sec_name}」两个名字" if sec_name
               else f"名字头一个词相同（{name.split()[0]}）")
        out.append({"id": f"{ORG_PREFIX}{r['name_norm']}", "name": r["name"], "trials": r["known_trials"] or 0, "in_review": bool(r["in_review"]),
                    "why": why, "strong": bool(sec_name)})
    return sorted(out, key=lambda x: (not x["strong"], -x["trials"]))[:5]


def country_panel(conn, org_id: str, fda=fda_fetch, sec=sec_fetch) -> dict:
    sp = _sponsor(conn, org_id)
    name = (sp["name"] if sp else None) or conn.execute(text("SELECT name FROM atlas_objects WHERE object_id = :o"), {"o": org_id}).scalar() or org_id
    secs = []
    cls = sp["lead_class"] if sp else None
    secs.append(_sec("class", "是公司、医院、高校还是个人", "官方栏目（登记库申办方类别）", **({"value": CLASS_ZH.get(cls, cls)} if cls else {"empty": True})))
    sec_names: list[str] = []
    try:
        got_self = self_report(name, sec(name))
        secs.append(got_self["section"])
        sec_names = got_self["names"]
    except Exception:  # noqa: BLE001 取不到不当成没有
        secs.append(_sec("self", "公司自己怎么说", SELF_STRENGTH, unavailable=True, note="暂时取不到，稍后再看"))
    sim = similar_orgs(conn, org_id, name, sec_names)
    secs.append(_sec("similar", "名字相近的对象", "提醒，不是结论", **({"objects": sim, "note": "可能是同一家，也可能不是；只并排给你看，不会自动并，请判之前对一下"} if sim else {"empty": True})))
    try:
        got = fda(name)
        recs = [{"source": "美国药监局召回名单", "country": r["country"], "state": r["state"], "city": r["city"]} for r in got["recalls"]]
        recs += [{"source": "美国药监局回应函", "address_text": c["address"] or None, "letter_date": c["letter_date"], "url": c["url"]} for c in got["crl"]]
        if recs:
            secs.append(_sec("fda", "官方名单上的企业地址", "官方栏目，强", records=recs))
        else:
            secs.append(_sec("fda", "官方名单上的企业地址", "官方栏目，强", empty=True, note=FDA_NONE))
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
