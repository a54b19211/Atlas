"""对象页（M59）：搜一个名字或编号，打开一个对象的一页。只读：不写库、不改说法。

读的都是已有的对象册 atlas_objects、说法表 atlas_claims（和骨架表），不要新表、不要迁移。
- 药对象自己名下常常一条说法都没有：药的说法记在别的对象上（受理号的 app.drug、监管名单的 reg.drug、试验的 trial.test_drugs）。
  所以一个对象的说法 = 记在它名下的（own）+ 别处说到它的（about）。about 只在 REF_PREDICATES 这几种说法里按"值里带它的编号"找，
  走说法表按说法名的索引，不扫全表。以后 M52/M53 加的说法在这张表里加一行。
- 中文公司名不是对象（受理号上只是文字）：搜到的公司名页叫"按名字汇集"，ref 形如 name-org:<名字>。
- 每条查询 2 秒封顶；说法多的分页（游标是说法编号，不用 OFFSET）。出处（标题、网址、原件日期）按版本号向 Fabric 批量取，取不到页面照开。
- 页面文字里不放内部编号、表名、英文代号：说法名、方法名、类型一律走下面的中文名表；ref 只出现在链接字段里。
"""
import json
import re
import time
from datetime import date, datetime

import httpx
from sqlalchemy import text

TIMEOUT = "2s"
PAGE = 20
TIMELINE_MAX = 100
LINKS_PER_KIND = 20
FABRIC_WAIT = 1.5  # 秒；Fabric 超过这个时间就放弃，条目写"原件暂时读不到"

KIND_LABEL = {"drug": "药", "org": "公司", "trial": "试验", "application": "受理号", "regulatory": "监管事项", "condition": "疾病"}
KIND_RANK = {"drug": 0, "org": 1, "trial": 2, "application": 3, "regulatory": 4, "condition": 5}
SCHEME_LABEL = {"dev_code": "研发代号", "nct": "登记号", "cde_accept": "受理号"}
NAME_ORG = "name-org:"  # 公司名汇集页的 ref 前缀

# 别处说到一个对象的说法：值里带着对象编号的那几种。药、公司、试验、受理号靠它们互相连起来。
REF_PREDICATES = ("trial.test_drugs", "trial.studies", "trial.sponsor", "app.drug", "reg.drug", "reg.application", "drug.possibly_same")

# 说法名 → (中文名, 分组)。表里没有的归"其他记录"，不露英文代号。
PREDICATES = {
    "trial.phase": ("试验阶段", "试验"), "trial.status": ("试验状态", "试验"), "trial.sponsor": ("申办方", "试验"),
    "trial.studies": ("研究的药", "试验"), "trial.test_drugs": ("试验药", "试验"), "trial.conditions": ("适应症", "试验"),
    "trial.first_posted": ("首次公布日", "试验"), "trial.site_countries": ("试验点所在国家", "试验"),
    "trial.first_phase3": ("疑似首个三期", "试验"), "trial.drug_aliases": ("药的别名写法", "试验"),
    "app.accept_date": ("受理日期", "受理"), "app.apply_type": ("申请类型", "受理"), "app.companies": ("申请公司", "受理"),
    "app.drug": ("对应的药", "受理"), "app.drug_name": ("药品名称", "受理"), "app.drug_type": ("药品类型", "受理"),
    "app.implied_license": ("默示许可", "受理"), "app.reg_class": ("注册分类", "受理"),
    "reg.accept_no": ("受理号", "监管名单"), "reg.applicant": ("申请人", "监管名单"), "reg.application": ("对应的受理号", "监管名单"),
    "reg.approval_no": ("批准文号", "监管名单"), "reg.approvals": ("批准情况", "监管名单"), "reg.dates": ("日期", "监管名单"),
    "reg.drug": ("对应的药", "监管名单"), "reg.drug_diff": ("药名对不上", "监管名单"), "reg.drug_name": ("药品名称", "监管名单"),
    "reg.list": ("所在名单", "监管名单"), "reg.protection": ("数据保护", "监管名单"), "reg.reg_class": ("注册分类", "监管名单"),
    "reg.spec": ("规格", "监管名单"), "reg.stage": ("阶段", "监管名单"),
    "org.country": ("所在国家", "公司"), "org.alias": ("别名", "公司"),
    "drug.alias": ("别名", "药"), "drug.identity": ("认成了哪个药", "药"), "drug.possibly_same": ("可能是同一个，待人核", "药"),
    "drug.name_check": ("是不是药名", "药"), "drug.approval_no": ("批准文号", "药"),
}
OTHER = ("其他记录", "其他")
GROUP_ORDER = ("试验", "受理", "监管名单", "公司", "药", "其他")
SHORT_LIST = {"btd": "突破性治疗", "priority": "优先审评", "data_protection": "数据保护", "conditional": "附条件批准"}
LIST_LABEL = {"btd": "突破性治疗药物名单", "priority": "优先审评名单", "data_protection": "数据保护名单", "conditional": "附条件批准名单"}
METHOD_LABEL = {"registry": "官方登记", "reviewed": "人复核的", "model": "模型判的"}
COUNTRY = {"CN": "中国", "US": "美国", "JP": "日本", "KR": "韩国", "GB": "英国", "DE": "德国", "FR": "法国", "CH": "瑞士", "IN": "印度",
           "CA": "加拿大", "AU": "澳大利亚", "IT": "意大利", "ES": "西班牙", "NL": "荷兰", "SG": "新加坡", "TW": "中国台湾", "HK": "中国香港"}
TRIAL_ZH = {
    "trial.status": {"RECRUITING": "招募中", "NOT_YET_RECRUITING": "尚未招募", "ACTIVE_NOT_RECRUITING": "进行中，不再招募", "COMPLETED": "已完成",
                     "TERMINATED": "已终止", "WITHDRAWN": "已撤回", "SUSPENDED": "暂停", "ENROLLING_BY_INVITATION": "邀请入组", "UNKNOWN": "状态不明"},
    "trial.phase": {"EARLY_PHASE1": "早期一期", "PHASE1": "一期", "PHASE2": "二期", "PHASE3": "三期", "PHASE4": "四期", "NA": "不适用"},
}
HIDDEN_KEYS = {"object_id", "via", "model", "country_method", "needs_review", "dated", "step", "node_ids", "anchor"}

_FABRIC_CACHE: dict = {}  # 版本号 → 出处（版本号不变，不用过期）


def label_of(predicate: str) -> tuple[str, str]:
    return PREDICATES.get(predicate, OTHER)


def method_label(method: str, value=None) -> str:
    if method == "registry" and isinstance(value, dict) and value.get("via"):
        return "程序按规则认的"
    return METHOD_LABEL.get(method, "其他")


# ── 值 → 人话 ────────────────────────────────────────────────────────
def render(predicate: str, value) -> str:
    """说法的值写成一句中文。字典里的英文键不显示，只显示值；对象编号不显示。"""
    if predicate in ("trial.status", "trial.phase"):
        table = TRIAL_ZH[predicate]
        return "、".join(table.get(str(v), str(v)) for v in (value if isinstance(value, list) else [value])) or "（空）"
    if predicate == "trial.conditions" and not value:
        return "（登记上没写）"  # _claim_row 里有登记原话时用原话
    if predicate == "reg.list" and isinstance(value, str):
        return LIST_LABEL.get(value, value)
    if predicate == "org.country" and isinstance(value, dict):
        code = str(value.get("country") or "")
        return COUNTRY.get(code.upper(), code or "未知")
    if predicate == "trial.test_drugs" and isinstance(value, dict):
        return "、".join(d.get("name", "") for d in value.get("drugs", []) if isinstance(d, dict)) or "（无）"
    if predicate == "drug.possibly_same" and isinstance(value, dict):
        return str(value.get("status") or "待人核")
    if predicate == "reg.dates" and isinstance(value, dict):
        return "；".join(f"{k}：{'、'.join(map(str, v)) if isinstance(v, list) else v}" for k, v in value.items())
    return _plain(value)


def _plain(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (str, int, float)):
        return str(value)
    if isinstance(value, list):
        return "、".join(x for x in (_plain(v) for v in value) if x)
    if isinstance(value, dict):
        if "name" in value and isinstance(value["name"], str):
            return value["name"]
        if value.get("unmatched") and isinstance(value.get("term"), str):
            return f"{value['term']}（没对上词表）"
        return "；".join(x for k, v in value.items() if k not in HIDDEN_KEYS for x in [_plain(v)] if x)
    return str(value)


def canon(value):
    """比较用的写法：列表按集合比（去重、不分顺序、不分大小写），试验药只比药名；一样的两条说法不算"前后不一样"。"""
    if isinstance(value, dict) and isinstance(value.get("drugs"), list):
        return canon(value["drugs"])
    if isinstance(value, dict) and isinstance(value.get("name"), str):
        return value["name"].strip().lower()
    if isinstance(value, list):
        return tuple(sorted({json.dumps(canon(v), ensure_ascii=False, sort_keys=True) for v in value}))
    if isinstance(value, str):
        return value.strip().lower()
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def object_ids_in(value) -> list[str]:
    """一个说法的值里点到的对象编号（任意深度的 object_id）。"""
    out = []
    if isinstance(value, dict):
        for k, v in value.items():
            if k == "object_id" and isinstance(v, str):
                out.append(v)
            else:
                out += object_ids_in(v)
    elif isinstance(value, list):
        for v in value:
            out += object_ids_in(v)
    return out


def shown(object_id: str, name: str | None) -> str:
    """列表里显示的名字：受理号的药名都一样，后面带上受理号才分得开。"""
    name = name or object_id.split(":")[-1]
    return f"{name}（{object_id.split(':')[-1]}）" if object_id.startswith("application:") else name


def kind_of(object_id: str) -> str:
    return object_id.split(":", 1)[0]


def _day(v) -> str | None:
    return v.isoformat() if isinstance(v, (date, datetime)) else (str(v) if v else None)


def _like(s: str) -> str:
    return re.sub(r"([\\%_])", r"\\\1", s)


def _begin(engine):
    from db.session import get_engine

    conn = (engine or get_engine()).begin()
    return conn


# ── 出处：按版本号向 Fabric 批量取 ─────────────────────────────────────
def fetch_sources(version_ids: list[str]) -> dict:
    """{版本号: {title, url, published_at, first_seen_at}}。取不到的不在结果里（页面写"原件暂时读不到"）。进程内缓存。"""
    want = [v for v in dict.fromkeys(version_ids) if v and v not in _FABRIC_CACHE]
    if want:
        try:
            from config.settings import APP

            headers = {"Authorization": f"Bearer {APP.FABRIC_READ_TOKEN}"}
            deadline = time.monotonic() + FABRIC_WAIT
            with httpx.Client(base_url=APP.FABRIC_API_URL, headers=headers, timeout=FABRIC_WAIT) as client:
                for i in range(0, len(want), 100):
                    if time.monotonic() > deadline:
                        break
                    r = client.get("/api/fabric/versions", params={"version_ids": ",".join(want[i:i + 100])})
                    r.raise_for_status()
                    for item in r.json().get("items", []):
                        pub = item.get("source_published_at")
                        _FABRIC_CACHE[item["version_id"]] = {
                            "title": item.get("title") or "", "url": item.get("source_url"),
                            "published_at": pub.get("value") if isinstance(pub, dict) else pub,
                            "first_seen_at": item.get("first_seen_at")}
        except Exception:  # noqa: BLE001 -- 取不到出处不影响页面
            pass
    return {v: _FABRIC_CACHE[v] for v in version_ids if v in _FABRIC_CACHE}


# ── 搜索 ─────────────────────────────────────────────────────────────
def _exact_keys(q: str) -> list[str]:
    from core_engine import objects

    up = q.strip().upper()
    keys = [f"trial:nct:{up}", f"application:cde_accept:{up}"]
    code = objects.dev_code(q)
    if code:
        keys.append(f"drug:dev_code:{code}")
    elif re.fullmatch(r"[A-Za-z0-9]+[- ][0-9]+", q.strip()):
        keys.append(f"drug:dev_code:{re.sub(r'[- ]', '', up)}")  # D3S-001 这类：登记在研发代号 D3S001 下
    keys += [f"drug:name:{objects.normalize_name(q)}", f"org:registry_name:{objects.normalize_name(q, org=True)}"]
    return keys


def search(q: str, limit: int = 20, engine=None) -> dict:
    """候选：一行一个，写类型、主名、因为什么被搜到、有几条说法。编号完全相同的放在 exact 里（页面直接跳）。"""
    q = (q or "").strip()
    if len(q) < 2:
        return {"query": q, "exact": None, "candidates": []}
    out, seen = [], set()
    with _begin(engine) as conn:
        conn.execute(text(f"SET LOCAL statement_timeout = '{TIMEOUT}'"))
        exact = None
        keys = _exact_keys(q)
        hits = sorted(conn.execute(text("SELECT object_id, kind, name FROM atlas_objects WHERE object_id = ANY(:k)"), {"k": keys}).mappings(),
                      key=lambda r: (KIND_RANK[r["kind"]], keys.index(r["object_id"])))  # 同类里研发代号排在名字前
        exact = dict(hits[0]) if hits else None
        # 批准文号：说法值整串相同
        approval = [r[0] for r in conn.execute(text(
            "SELECT DISTINCT subject_id FROM atlas_claims WHERE predicate IN ('reg.approval_no','drug.approval_no') AND value = CAST(:v AS jsonb) LIMIT 5"),
            {"v": json.dumps(q, ensure_ascii=False)})]
        pat = f"%{_like(q)}%"
        rows = conn.execute(text(
            "SELECT * FROM (SELECT object_id, kind, name, id_scheme, id_value, "
            "(id_value ILIKE :p OR name ILIKE :p) AS hit, "
            "row_number() OVER (PARTITION BY kind ORDER BY (lower(name) LIKE :pre) DESC, length(name), object_id) AS rn "
            "FROM atlas_objects WHERE name ILIKE :p OR id_value ILIKE :p) t WHERE rn <= :cap ORDER BY rn LIMIT 80"),
            {"p": pat, "pre": _like(q.lower()) + "%", "cap": 6}).mappings().all()
        cand = []
        for r in rows:
            by = "名字"
            if q.lower() in (r["id_value"] or "").lower() and r["id_scheme"] in SCHEME_LABEL:
                by = SCHEME_LABEL[r["id_scheme"]]
            cand.append({"ref": r["object_id"], "kind": r["kind"], "name": r["name"] or r["id_value"], "matched_by": by})
        for oid in approval:
            cand.append({"ref": oid, "kind": kind_of(oid), "name": None, "matched_by": "批准文号"})
        if exact:
            cand.insert(0, {"ref": exact["object_id"], "kind": exact["kind"], "name": exact["name"], "matched_by": "编号完全相同"})
        # 别名：药的别名说法里写着这个字
        for r in conn.execute(text(
                "SELECT subject_id, value FROM atlas_claims WHERE predicate IN ('drug.alias','org.alias') AND value::text ILIKE :p LIMIT 10"), {"p": pat}):
            cand.append({"ref": r[0], "kind": kind_of(r[0]), "name": None, "matched_by": "别名"})
        # 公司名：受理号、监管名单上写的中文公司名（对象册里没有这个公司对象，按名字汇集）
        if re.search(r"[一-鿿]", q) and len(q) >= 2:
            for r in conn.execute(text(
                    "SELECT n, count(*) FROM (SELECT jsonb_array_elements_text(value) AS n FROM atlas_claims "
                    "WHERE predicate = 'app.companies' AND value::text LIKE :p UNION ALL "
                    "SELECT value #>> '{}' FROM atlas_claims WHERE predicate = 'reg.applicant' AND value::text LIKE :p) t "
                    "WHERE n LIKE :p AND n !~ '[;；（(]' GROUP BY n ORDER BY (n = :q) DESC, 2 DESC LIMIT 6"), {"p": pat, "q": q}):
                cand.append({"ref": NAME_ORG + r[0], "kind": "org", "name": r[0], "matched_by": "公司名（受理号、监管名单上写的）", "by_name": True, "count": r[1]})
        # 名字补全 + 说法条数（名下 + 说到它的）
        ids = [c["ref"] for c in cand if not c["ref"].startswith(NAME_ORG)]
        names = dict(conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:i)"), {"i": ids}).all()) if ids else {}
        own = dict(conn.execute(text("SELECT subject_id, count(*) FROM atlas_claims WHERE subject_id = ANY(:i) GROUP BY 1"), {"i": ids}).all()) if ids else {}
        about = _about_counts(conn, [i for i in ids if kind_of(i) in ("drug", "org", "trial", "application")][:12])
        for c in cand:
            key = c["ref"]
            if key in seen:
                continue
            seen.add(key)
            out.append({"ref": key, "kind": c["kind"], "kind_label": KIND_LABEL.get(c["kind"], "其他"), "name": c["name"] or names.get(key, ""),
                        "matched_by": c["matched_by"], "claim_count": c.get("count", own.get(key, 0) + about.get(key, 0))})
    out.sort(key=lambda c: (c["matched_by"] != "编号完全相同", KIND_RANK.get(c["kind"], 9)))
    exact_ref = out[0]["ref"] if out and out[0]["matched_by"] == "编号完全相同" else None
    return {"query": q, "exact": {"ref": exact_ref} if exact_ref else None, "candidates": out[:limit]}


def _about_counts(conn, ids: list[str]) -> dict:
    """几个对象各被别处的说法点到几次：一次扫（REF_PREDICATES 那几种），按值里带引号的编号数。"""
    if not ids:
        return {}
    pat = "\"(" + "|".join(re.escape(i) for i in ids) + ")\""
    counts: dict = {}
    for (v,) in conn.execute(text("SELECT value::text FROM atlas_claims WHERE predicate = ANY(:p) AND value::text ~ :re"), {"p": list(REF_PREDICATES), "re": pat}):
        for m in set(re.findall(pat, v)):
            counts[m] = counts.get(m, 0) + 1
    return counts


# ── 一个对象的页 ─────────────────────────────────────────────────────
def _scope(ref: str):
    """"说到它的"说法的条件：返回 (WHERE 片段, 参数)。公司名汇集页没有名下的说法，只有这一种。"""
    if ref.startswith(NAME_ORG):
        name = ref[len(NAME_ORG):]
        # 受理号上几家公司有时写成一个字符串（用分号连着），所以按"文字里含这个名字"取，不按整串相等
        return ("(c.predicate IN ('app.companies', 'reg.applicant') AND c.value::text LIKE :nl)", {"nl": f"%{_like(name)}%"})
    return ("(c.predicate = ANY(:rp) AND c.value::text LIKE :lk)", {"rp": list(REF_PREDICATES), "lk": f'%"{_like(ref)}"%'})


COLS = ("c.claim_id, c.subject_id, c.predicate, c.value, c.method, c.version_id, c.quote, c.event_date, c.source_date, c.created_at")


def _claim_row(r, own: bool, names: dict) -> dict:
    label, group = label_of(r["predicate"])
    shown_text = render(r["predicate"], r["value"])
    if r["predicate"] == "trial.conditions" and not r["value"] and r["quote"]:
        shown_text = r["quote"]  # 值里只放对上了 MeSH 的适应症；登记上的原话在 quote 里
    parts = r["value"] if r["predicate"] == "trial.site_countries" and isinstance(r["value"], list) else None
    return {"claim_id": r["claim_id"], "predicate": r["predicate"], "label": label, "group": group, "text": shown_text, "parts": parts,
            "own": own, "about_name": None if own else (names.get(r["subject_id"]) or ""), "about_ref": None if own else r["subject_id"],
            "method": r["method"], "method_label": method_label(r["method"], r["value"]), "model_judged": r["method"] == "model",
            "version_id": r["version_id"], "event_date": _day(r["event_date"]), "source_date": _day(r["source_date"]),
            "collected_at": r["created_at"].isoformat() if r["created_at"] else None, "quote": r["quote"] or "", "value": r["value"]}


def display_names(conn, ids: list[str]) -> dict:
    """列表里显示的名字：受理号后面带编号；监管事项后面带名单名和进名单日期，同名的几条才分得开。"""
    ids = list(dict.fromkeys(ids))
    if not ids:
        return {}
    base = dict(conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:i)"), {"i": ids}).all())
    reg = [i for i in ids if i.startswith("regulatory:")]
    extra = {}
    if reg:
        for s, v, d in conn.execute(text("SELECT subject_id, value #>> '{}', source_date FROM atlas_claims WHERE predicate = 'reg.list' AND subject_id = ANY(:i)"), {"i": reg}):
            extra[s] = f"{SHORT_LIST.get(v, v)}，{_day(d)}" if d else SHORT_LIST.get(v, v)
    out = {}
    for i in ids:
        name = base.get(i) or i.split(":")[-1]
        if i in extra:
            name = f"{name}（{extra[i]}）"
        out[i] = shown(i, name) if i.startswith("application:") else name
    return out


def _block(conn, ref, where, params, by_name, own: bool, group, cursor, limit, skip_preds, sources) -> dict:
    """一块说法（名下的，或别处说到它的）：各类各多少条、选中的一类的一页。翻页用说法编号做游标。"""
    counts: dict = {}
    if own:
        if not by_name:
            for p, n in conn.execute(text("SELECT predicate, count(*) FROM atlas_claims WHERE subject_id = :o GROUP BY 1"), {"o": ref}):
                counts[label_of(p)[1]] = counts.get(label_of(p)[1], 0) + n
    else:
        for p, n in conn.execute(text(f"SELECT c.predicate, count(*) FROM atlas_claims c WHERE {where} GROUP BY 1"), params):
            counts[label_of(p)[1]] = counts.get(label_of(p)[1], 0) + n
    groups = [{"group": g, "label": g, "count": counts[g]} for g in GROUP_ORDER if g in counts]
    chosen = group if group in counts else (groups[0]["group"] if groups else None)
    rows = []
    if chosen:
        cond = "c.predicate = ANY(:gp)" if chosen != "其他" else "NOT (c.predicate = ANY(:known))"
        gp = {"gp": [p for p in PREDICATES if label_of(p)[1] == chosen], "known": list(PREDICATES), "cur": cursor if cursor else 2 ** 62, "n": limit + 1}
        if own:
            rows = conn.execute(text(f"SELECT {COLS} FROM atlas_claims c WHERE c.subject_id = :o AND {cond} AND c.predicate <> ALL(:skip) AND c.claim_id < :cur ORDER BY c.claim_id DESC LIMIT :n"),
                                {**gp, "o": ref, "skip": list(skip_preds)}).mappings().all()
        else:
            rows = conn.execute(text(f"SELECT {COLS} FROM atlas_claims c WHERE {where} AND {cond} AND c.claim_id < :cur ORDER BY c.claim_id DESC LIMIT :n"),
                                {**params, **gp}).mappings().all()
    more = len(rows) > limit
    rows = rows[:limit]
    names = display_names(conn, list({r["subject_id"] for r in rows})) if not own else {}
    items = [_claim_row(r, own, names) for r in rows]
    src = sources([i["version_id"] for i in items if i["version_id"]])
    for i in items:
        s = src.get(i["version_id"]) if i["version_id"] else None
        i["source"] = s
        i["source_missing"] = bool(i["version_id"]) and s is None
    return {"count": sum(counts.values()), "groups": groups, "group": chosen,
            "items": [{k: v for k, v in i.items() if k not in ("predicate", "version_id", "value", "group", "quote")} for i in items],
            "cursor": rows[-1]["claim_id"] if more and rows else None}


def page(ref: str, block: str | None = None, group: str | None = None, cursor: int | None = None, limit: int = PAGE, engine=None, sources=fetch_sources) -> dict | None:
    """一个对象的一页。ref 不存在返回 None。
    claims 分两块：own（记在它名下的）、about（别处说到它的），各有自己的数、分类和翻页。
    block 指定时只回这一块（翻页、换类用），其余部分不重算。"""
    t0 = time.monotonic()
    limit = max(1, min(limit, 100))
    by_name = ref.startswith(NAME_ORG)
    with _begin(engine) as conn:
        conn.execute(text(f"SET LOCAL statement_timeout = '{TIMEOUT}'"))
        if by_name:
            obj = {"object_id": ref, "kind": "org", "id_scheme": "name", "id_value": ref[len(NAME_ORG):], "name": ref[len(NAME_ORG):]}
        else:
            obj = conn.execute(text("SELECT object_id, kind, id_scheme, id_value, name FROM atlas_objects WHERE object_id = :o"), {"o": ref}).mappings().first()
            if obj is None:
                return None
            obj = dict(obj)
        where, params = _scope(ref)
        conflicts, conflict_preds = ([], []) if by_name else _conflicts(conn, ref, sources)
        out = {"ref": ref, "kind": obj["kind"], "kind_label": KIND_LABEL.get(obj["kind"], "其他"), "name": obj["name"] or obj["id_value"]}
        blocks = {}
        for b in ("own", "about"):
            if block in (None, b):
                blocks[b] = _block(conn, ref, where, params, by_name, b == "own", group if block == b else None, cursor if block == b else None, limit,
                                   conflict_preds if b == "own" else [], sources)
        out["claims"] = {**blocks, "conflicts": conflicts}
        if block is None:
            links = _links(conn, obj, ref, where, params, by_name)
            out.update(header=_header(conn, obj, by_name), timeline=_timeline(conn, ref, where, params, by_name, sources), links=links,
                       graph=None if by_name else _graph(conn, ref), unmatched=_unmatched(conn, obj, ref, by_name, links))
    out["took_ms"] = int((time.monotonic() - t0) * 1000)
    return out


def _conflicts(conn, ref, sources):
    """(并排块, 这些说法名)：名下同一类说法有两个以上不同的值。这些说法在名下的表格里不再重复出现。"""
    rows = conn.execute(text(f"SELECT {COLS} FROM atlas_claims c WHERE c.subject_id = :o AND c.predicate IN "
                             "(SELECT predicate FROM atlas_claims WHERE subject_id = :o GROUP BY 1 HAVING count(*) > 1) ORDER BY c.claim_id DESC LIMIT 200"), {"o": ref}).mappings().all()
    by: dict = {}
    for r in rows:
        by.setdefault(r["predicate"], []).append(r)
    out, preds = [], []
    for p, rs in by.items():
        if len({json.dumps(canon(r["value"]), ensure_ascii=False) for r in rs}) < 2:
            continue
        src = sources([r["version_id"] for r in rs if r["version_id"]])
        its = []
        for k, r in enumerate(rs):
            row = _claim_row(r, True, {})
            s = src.get(r["version_id"]) if r["version_id"] else None
            its.append({**{x: row[x] for x in ("claim_id", "label", "text", "method_label", "model_judged", "event_date", "source_date", "collected_at")},
                        "source": s, "source_missing": bool(r["version_id"]) and s is None, "latest": k == 0})
        out.append({"label": label_of(p)[0], "items": its})
        preds.append(p)
    return out, preds


def _header(conn, obj, by_name) -> dict:
    aliases, ids, flags = [], [], []
    if by_name:
        flags.append({"text": "这家公司在库里还不是一个对象，下面是按名字汇集的：写着这个名字的受理号和监管事项", "tone": "warn"})
        return {"aliases": [], "ids": [], "flags": flags, "merged": []}
    ref = obj["object_id"]
    if obj["id_scheme"] in SCHEME_LABEL:
        ids.append({"label": SCHEME_LABEL[obj["id_scheme"]], "value": obj["id_value"]})
    for r in conn.execute(text("SELECT predicate, value, method FROM atlas_claims WHERE subject_id = :o AND predicate IN ('drug.alias','org.alias','drug.approval_no','reg.approval_no','drug.name_check','org.country') ORDER BY claim_id"), {"o": ref}).mappings():
        v = r["value"]
        if r["predicate"] in ("drug.alias", "org.alias"):
            for a in (v.get("aliases") if isinstance(v, dict) else v) or []:
                if a and a not in [x["text"] for x in aliases]:
                    aliases.append({"text": str(a)})
        elif r["predicate"].endswith("approval_no"):
            ids.append({"label": "批准文号", "value": _plain(v)})
        elif r["predicate"] == "drug.name_check" and isinstance(v, dict) and v.get("verdict") == "not_drug_name":
            flags.append({"text": "不是药名" + ("（模型判的）" if r["method"] == "model" else ""), "tone": "warn"})
        elif r["predicate"] == "drug.name_check" and isinstance(v, dict) and v.get("verdict") == "unsure":
            flags.append({"text": "是不是药名还没判准", "tone": "warn"})
        elif r["predicate"] == "org.country":
            flags.append({"text": "国别是模型判的" if r["method"] == "model" else "国别经人复核", "tone": "info"})
    if obj["kind"] == "org":
        try:
            s = conn.execute(text("SELECT needs_review FROM atlas_sponsors WHERE name_norm = :n"), {"n": obj["id_value"]}).first()
            if s and s[0]:
                flags.append({"text": "国别待复核", "tone": "warn"})
        except Exception:  # noqa: BLE001 -- 申办方表不在就不出这一条
            pass
    return {"aliases": aliases, "ids": ids, "flags": flags, "merged": []}


TIMELINE_KIND = {"app": "受理", "reg": "进监管名单", "trial": "试验登记", "org": "公司", "drug": "药"}


def _timeline(conn, ref, where, params, by_name, sources) -> list[dict]:
    rows = []
    if not by_name:
        rows += conn.execute(text(f"SELECT {COLS} FROM atlas_claims c WHERE c.subject_id = :o AND (c.event_date IS NOT NULL OR c.source_date IS NOT NULL) ORDER BY coalesce(c.event_date, c.source_date) DESC LIMIT 200"), {"o": ref}).mappings().all()
    rows += conn.execute(text(f"SELECT {COLS} FROM atlas_claims c WHERE {where} AND (c.event_date IS NOT NULL OR c.source_date IS NOT NULL) ORDER BY coalesce(c.event_date, c.source_date) DESC LIMIT 200"), params).mappings().all()
    seen, picked = set(), []
    for r in rows:
        day = _day(r["event_date"] or r["source_date"])
        key = (r["subject_id"], day, r["predicate"].split(".")[0])
        if key in seen:
            continue
        seen.add(key)
        picked.append((day, r))
    picked.sort(key=lambda x: x[0], reverse=True)
    picked = picked[:TIMELINE_MAX]
    subj = list({r["subject_id"] for _, r in picked})
    names = dict(conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:i)"), {"i": subj}).all()) if subj else {}
    lists = dict(conn.execute(text("SELECT subject_id, value #>> '{}' FROM atlas_claims WHERE predicate = 'reg.list' AND subject_id = ANY(:i)"), {"i": subj}).all()) if subj else {}
    src = sources([r["version_id"] for _, r in picked if r["version_id"]])
    out = []
    for day, r in picked:
        head = r["predicate"].split(".")[0]
        what = TIMELINE_KIND.get(head, "记录")
        if head == "reg" and lists.get(r["subject_id"]):
            what = "进" + LIST_LABEL.get(lists[r["subject_id"]], "监管名单")
        who = names.get(r["subject_id"]) or ""
        s = src.get(r["version_id"]) if r["version_id"] else None
        out.append({"date": day, "kind": what, "text": f"{what}：{who}" if who and r["subject_id"] != ref else (what if r["predicate"] == "app.accept_date" else f"{what}：{label_of(r['predicate'])[0]}"),
                    "claim_id": r["claim_id"], "source": s, "ref": r["subject_id"] if r["subject_id"] != ref else None})
    return out


def _links(conn, obj, ref, where, params, by_name) -> list[dict]:
    ids: dict = {}
    if not by_name:
        for (v,) in conn.execute(text("SELECT value FROM atlas_claims WHERE subject_id = :o AND value::text LIKE '%object_id%' ORDER BY claim_id DESC LIMIT 300"), {"o": ref}):
            for i in object_ids_in(v):
                ids[i] = True
    for (s,) in conn.execute(text(f"SELECT DISTINCT c.subject_id FROM atlas_claims c WHERE {where} LIMIT 3000"), params):
        ids[s] = True
    ids.pop(ref, None)
    # 公司：受理号、监管名单上写的公司名（对象册里没有这些公司的对象，点进去是"按名字汇集"页）
    co_sources = [i for i in ids if kind_of(i) in ("application", "regulatory")]
    if kind_of(ref) in ("application", "regulatory"):
        co_sources.append(ref)
    company_names: dict = {}
    if co_sources and not by_name:
        for (v,) in conn.execute(text("SELECT value FROM atlas_claims WHERE predicate IN ('app.companies', 'reg.applicant') AND subject_id = ANY(:s) LIMIT 2000"), {"s": co_sources[:500]}):
            for n in (v if isinstance(v, list) else [v]):
                for part in re.split(r"[;；]", str(n)):
                    if part.strip() and not re.search(r"[（(]", part):
                        company_names[part.strip()] = company_names.get(part.strip(), 0) + 1
    by_kind: dict = {}
    for i in ids:
        by_kind.setdefault(kind_of(i), []).append(i)
    out = []
    for kind in sorted(by_kind, key=lambda k: KIND_RANK.get(k, 9)):
        lst = sorted(by_kind[kind])
        names = display_names(conn, lst[:LINKS_PER_KIND])
        out.append({"kind": kind, "label": KIND_LABEL.get(kind, "其他"), "total": len(lst),
                    "items": [{"ref": i, "name": names.get(i) or i.split(":")[-1]} for i in lst[:LINKS_PER_KIND]]})
    if company_names:
        ranked = sorted(company_names, key=lambda n: -company_names[n])
        out.append({"kind": "company_name", "label": "公司（按名字）", "total": len(ranked),
                    "items": [{"ref": NAME_ORG + n, "name": n} for n in ranked[:LINKS_PER_KIND]]})
    return out


def _unmatched(conn, obj, ref, by_name, links) -> list[dict]:
    out = []
    if by_name:
        out += _english_org_hints(conn, obj["id_value"])
        return out
    # 可能是同一个、没人核过
    for r in conn.execute(text("SELECT subject_id, value FROM atlas_claims WHERE predicate = 'drug.possibly_same' AND (subject_id = :o OR value->>'object_id' = :o) ORDER BY claim_id DESC LIMIT 20"), {"o": ref}):
        other = r[1].get("object_id") if r[0] == ref else r[0]
        n = conn.execute(text("SELECT name FROM atlas_objects WHERE object_id = :o"), {"o": other}).scalar()
        out.append({"kind": "可能是同一个，待人核", "text": f"{obj['name']} 和 {n or other.split(':')[-1]} 可能是同一个，还没有人核过", "ref": other})
    # 名单、受理号上写着这个药名，但没挂到药对象上
    if obj["kind"] == "drug" and obj["name"] and len(obj["name"]) >= 4:
        linked = {i["ref"] for l in links for i in l["items"]}
        pats = {f"%{_like(obj['name'])}%", f"%{_like(re.sub(r'[- ]', '', obj['name']))}%"}
        rows = conn.execute(text("SELECT object_id, kind, name FROM atlas_objects WHERE kind IN ('application','regulatory') AND (name ILIKE ANY(:p)) LIMIT 60"), {"p": list(pats)}).all()
        miss = [r for r in rows if r[0] not in linked]
        if miss:
            counted = {l["kind"]: l["total"] for l in links}
            for r in miss[:30]:
                out.append({"kind": "名单上有这个药名，还没挂到药对象", "text": f"{KIND_LABEL[r[1]]}「{r[0].split(':')[-1] if r[1] == 'application' else r[2]}」写着 {r[2]}", "ref": r[0]})
    return out


def _english_org_hints(conn, name: str) -> list[dict]:
    """中文公司名对不上英文公司对象：用共同的药找线索。这家名下的受理号对应哪些药 → 哪些试验在试这些药 → 这些试验的申办方是谁。
    只是线索（"可能是同一家，没人核过"），共同的药越多越靠前；不改任何东西。"""
    drugs = set()
    for (v,) in conn.execute(text("SELECT value FROM atlas_claims WHERE predicate = 'app.drug' AND subject_id IN (SELECT subject_id FROM atlas_claims WHERE predicate = 'app.companies' AND value::text LIKE :nl LIMIT 3000) LIMIT 3000"),
                             {"nl": f"%{_like(name)}%"}):
        drugs.update(object_ids_in(v))
    if not drugs:
        return []
    trials: dict = {}
    for s, v in conn.execute(text("SELECT subject_id, value FROM atlas_claims WHERE predicate = 'trial.test_drugs' ORDER BY claim_id DESC LIMIT 5000")):
        common = drugs & set(object_ids_in(v))
        if common and s not in trials:
            trials[s] = common
    if not trials:
        return []
    orgs: dict = {}
    for s, v in conn.execute(text("SELECT subject_id, value FROM atlas_claims WHERE predicate = 'trial.sponsor' AND subject_id = ANY(:t)"), {"t": list(trials)}):
        for o in object_ids_in(v):
            orgs.setdefault(o, set()).update(trials[s])
    names = dict(conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:i)"), {"i": list(orgs)}).all())
    ranked = sorted(orgs.items(), key=lambda kv: -len(kv[1]))[:5]
    return [{"kind": "可能是同一家，待人核", "text": f"{names.get(o, o.split(':')[-1])}：和这家名下受理号有 {len(d)} 个共同的药，可能是同一家，还没有人核过", "ref": o} for o, d in ranked]


def _graph(conn, ref) -> dict | None:
    """药认到了公开底图的节点时：这个药的靶点和相连的疾病，"来自公开底图"。没认到、没有在用底图就不出这一块。"""
    if kind_of(ref) != "drug":
        return None
    try:
        row = conn.execute(text("SELECT value FROM atlas_claims WHERE subject_id = :o AND predicate = 'drug.identity' ORDER BY claim_id DESC LIMIT 1"), {"o": ref}).first()
        if not row:
            return None
        anchor = (row[0] or {}).get("anchor") or {}
        nodes = anchor.get("node_ids") or ([anchor["node_id"]] if anchor.get("node_id") else [])
        ver = conn.execute(text("SELECT version_id FROM atlas_skeleton_versions WHERE status = 'active'")).scalar()
        if not nodes or ver is None:
            return None
        got = {"targets": [], "diseases": []}
        for kind, key, flt in (("drug_gene", "targets", "AND e.is_target"), ("drug_disease", "diseases", "")):
            for (name, sym) in conn.execute(text(
                    f"SELECT n.name, n.symbol FROM atlas_skel_edges e JOIN atlas_skel_nodes n ON n.version_id = e.version_id AND n.node_id = e.dst_id "
                    f"WHERE e.version_id = :v AND e.edge_kind = :k AND e.src_id = ANY(:s) {flt} LIMIT 30"), {"v": ver, "k": kind, "s": nodes}):
                got[key].append(sym or name or "")
        return {"from": "来自公开底图", **got} if got["targets"] or got["diseases"] else None
    except Exception:  # noqa: BLE001
        return None
