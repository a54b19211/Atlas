"""属地（M32 第一批）：地名表、按名称判省市、申办方属地表、字典一侧的中文全称判省市、复核、试验点省份。

  load                         校验 ontology/regions.json，打印版本、条数和重名项（不写库）
  recompute [--census 盘号]     重算属地表 atlas_sponsor_regions 和 atlas_org_regions，写复核单和未识别写法两个 CSV（R2、R2a、R3、R5）
  review --name|--dict-id ...  写复核结论（--clear 撤销）；存在 atlas_region_reviews，重算不丢
  sites --check                试验点省份的换算检查（R7、A6）
  coverage                     覆盖率（A2）和第一批要贴给主人的那张表

表在 V039。"中国申办方"只用 census.is_china_sponsor 一处判法，再加企业（lead_class=INDUSTRY）；医院、高校不判。
这一批没有集团归并（子公司各算各的省），没有模型候选，不写对象册说法，不碰 atlas_sponsors 和 M7 的代码。
"""
import csv
import json
import re
import sys
import time
from collections import Counter
from functools import lru_cache
from pathlib import Path

from sqlalchemy import text

REGIONS_FILE = Path(__file__).resolve().parents[1] / "ontology" / "regions.json"
HK, MO = "810000", "820000"
DUAL_HQ_PREFIX = "中美双总部"
ROW_LIMIT = 200000
WORD = re.compile(r"[a-z0-9']+")
CJK = re.compile(r"[一-鿿]")


def tokens(value) -> list[str]:
    """小写、弯撇号换直撇号、按字母数字切词（撇号留在词里，Xi'an 是一个词）。"""
    return WORD.findall(str(value or "").lower().replace("’", "'"))


def _key(value) -> str:
    return " ".join(tokens(value)).replace("'", "")


@lru_cache(maxsize=4)
def load_regions(path: Path = REGIONS_FILE) -> dict:
    """读地名表并建索引；重名表由程序从全表里找（拼音去撇号后相同、分属不同省的城市）。校验不过抛 ValueError。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    provinces = {p["code"]: p for p in raw["provinces"]}
    cities = {c["code"]: c for c in raw["cities"]}
    problems = []
    if len(provinces) != 33 or len(raw["provinces"]) != 33:
        problems.append(f"省级要 33 个，实际 {len(raw['provinces'])}")
    if len(cities) != len(raw["cities"]):
        problems.append("城市代码有重复")
    if sum(c["province"] == "320000" and c.get("level") not in ("county", "district") for c in raw["cities"]) != 13:
        problems.append("江苏要 13 个设区市")
    for c in raw["cities"]:
        if c["province"] not in provinces or not c["code"].startswith(c["province"][:2]):
            problems.append(f"城市 {c['code']} 的省不对")
    by_en: dict[str, set] = {}
    for c in raw["cities"]:
        for e in c["en"]:
            by_en.setdefault(_key(e), set()).add(c["code"])
    ambiguous = {k: sorted(v) for k, v in by_en.items() if len({cities[x]["province"] for x in v}) > 1}
    defaults = raw.get("ambiguous_defaults", {})
    for k, v in defaults.items():
        if k not in ambiguous or v not in ambiguous[k]:
            problems.append(f"默认项 {k} 不在重名表里")
    # 省名和省名别名：同一写法不能对到两个省
    alias: dict[str, str] = {}

    def put(name, code):
        if alias.setdefault(_key(name), code) != code:
            problems.append(f"写法 {name} 对到两个省")
    for p in raw["provinces"]:
        for e in p["en"]:
            put(e, p["code"])
    for code, names in raw["state_aliases"].items():
        if code not in provinces:
            problems.append(f"别名的省 {code} 不存在")
        for n in names:
            put(n, code)
    prov_phrase = {tuple(tokens(e)): p["code"] for p in raw["provinces"] for e in p["en"]}
    city_phrase, city_alias = {}, {}
    for c in raw["cities"]:
        for e in c["en"]:
            if _key(e) in ambiguous:
                continue
            city_phrase[tuple(tokens(e))] = c["code"]
            city_alias[_key(e)] = c["code"]
    amb_phrase = {}
    for c in raw["cities"]:
        for e in c["en"]:
            if _key(e) in ambiguous:
                amb_phrase[tuple(tokens(e))] = _key(e)
    # 中文名
    zh_prov = {}
    for p in raw["provinces"]:
        for suf in ("", "省", "市", "自治区", "壮族自治区", "回族自治区", "维吾尔自治区", "特别行政区"):
            zh_prov.setdefault(p["zh"] + suf, p["code"])
    zh_city = {}
    for c in raw["cities"]:
        if c["zh"] in zh_prov:   # 如吉林市、海南州：不当省名用，也不单独按中文认
            continue
        for suf in ("", "市"):
            zh_city.setdefault(c["zh"] + suf, c["code"])
    if problems:
        raise ValueError("; ".join(problems))
    return {"raw": raw, "version": raw["version"], "provinces": provinces, "cities": cities,
            "prov_phrase": prov_phrase, "city_phrase": city_phrase, "amb_phrase": amb_phrase, "ambiguous": ambiguous,
            "defaults": defaults, "alias": alias, "city_alias": city_alias, "zh_prov": zh_prov, "zh_city": zh_city,
            "foreign": {tuple(tokens(t)) for t in raw["foreign_tokens"]},
            "taiwan": {tuple(tokens(t)) for t in raw["taiwan_tokens"]},
            "traps": [tuple(tokens(t)) for t in raw["name_traps"]],
            "suffixes": sorted((tuple(tokens(s)) for s in raw["state_suffixes"]), key=len, reverse=True)}


def province_name(code) -> str | None:
    return load_regions()["provinces"][code]["zh"] if code in load_regions()["provinces"] else None


def city_name(code) -> str | None:
    reg = load_regions()
    if not code:
        return None
    if code in reg["cities"]:
        return reg["cities"][code]["zh"]
    for p in reg["provinces"].values():
        if p.get("city_code") == code:
            return p["zh"]
    return None


def valid_place(province: str, city: str | None) -> bool:
    reg = load_regions()
    if province not in reg["provinces"]:
        return False
    if not city:
        return True
    if city in reg["cities"]:
        return reg["cities"][city]["province"] == province
    return reg["provinces"][province].get("city_code") == city


def _cand(province, city, reason) -> dict:
    return {"province_code": province, "city_code": city, "reason": reason}


def _empty() -> dict:
    return {"province": None, "city": None, "ambiguous": False, "candidates": [], "evidence": None}


# ── R3 按名称判（英文登记名）─────────────────────────────────────────
def _scan(toks: list[str], phrases, masked: set):
    """在词序列里找词组（最长优先，不重叠），返回 [(起, 止, 词组)]。"""
    longest = max((len(p) for p in phrases), default=1)
    out, i = [], 0
    while i < len(toks):
        hit = None
        for n in range(min(longest, len(toks) - i), 0, -1):
            if any(j in masked for j in range(i, i + n)):
                continue
            if tuple(toks[i:i + n]) in phrases:
                hit = (i, i + n, tuple(toks[i:i + n]))
                break
        if hit:
            out.append(hit)
            i = hit[1]
        else:
            i += 1
    return out


def judge_name(name: str) -> dict:
    """英文登记名按名称判省市。省名取省，同省的市名取市；只有非重名市名取市和它的省；Suzhou 默认江苏苏州并标歧义；
    其余重名城市、两个省、外国字样、台湾字样都不取，只写候选；拼错的不猜。"""
    reg = load_regions()
    toks = tokens(name)
    masked: set = set()
    for trap in reg["traps"]:
        for s, e, _ in _scan(toks, {trap}, set()):
            masked.update(range(s, e))
    out = _empty()
    provs = {}
    for s, e, ph in _scan(toks, set(reg["prov_phrase"]), masked):
        provs.setdefault(reg["prov_phrase"][ph], " ".join(toks[s:e]))
    cities = {}
    for s, e, ph in _scan(toks, set(reg["city_phrase"]), masked):
        cities.setdefault(reg["city_phrase"][ph], " ".join(toks[s:e]))
    ambs = [(reg["amb_phrase"][ph], " ".join(toks[s:e])) for s, e, ph in _scan(toks, set(reg["amb_phrase"]), masked)]
    foreign = [" ".join(toks[s:e]) for s, e, _ in _scan(toks, reg["foreign"], masked)]
    taiwan = [" ".join(toks[s:e]) for s, e, _ in _scan(toks, reg["taiwan"], masked)]
    prov_of = lambda code: reg["cities"][code]["province"]  # noqa: E731

    found = set(provs) | {prov_of(c) for c in cities}
    chosen: dict[str, str] = {}      # 重名项里取定的城市 → 原文
    unresolved: list[tuple[str, str]] = []
    for key, word in ambs:
        options = reg["ambiguous"][key]
        match = [o for o in options if prov_of(o) in found]
        if match:                    # 名称里同时有该市所在省的省名
            chosen[match[0]] = word
        elif key in reg["defaults"] and not found:
            chosen[reg["defaults"][key]] = word
            out["ambiguous"] = True
            out["candidates"] += [_cand(prov_of(o), o, f'"{word}" 也可能是{province_name(prov_of(o))}{city_name(o)}')
                                  for o in options if o != reg["defaults"][key]]
        else:
            unresolved.append((key, word))
    found |= {prov_of(c) for c in chosen}

    def possible():
        got = {(p, None) for p in provs} | {(prov_of(c), c) for c in cities} | {(prov_of(c), c) for c in chosen}
        for key, _ in unresolved:
            got |= {(prov_of(o), o) for o in reg["ambiguous"][key]}
        return sorted(got, key=lambda x: (x[0], x[1] or ""))

    if taiwan:
        out["ambiguous"], out["candidates"] = False, [_cand(None, None, f'名称含台湾字样 "{taiwan[0]}"')]
        return out
    if foreign:
        out["ambiguous"] = False
        out["candidates"] = [_cand(p, c, f'名称含外国字样 "{foreign[0]}"') for p, c in possible()]
        return out
    if unresolved or len(found) > 1:
        out["ambiguous"] = False
        reason = "重名城市" if unresolved else "名称里有两个省的地名"
        out["candidates"] = [_cand(p, c, reason) for p, c in possible()]
        return out
    if not found:
        return out
    prov = next(iter(found))
    here = [c for c in list(cities) + list(chosen) if prov_of(c) == prov]
    city = here[0] if len(here) == 1 else (reg["provinces"][prov].get("city_code") if not here else None)
    words = list(dict.fromkeys(list(provs.values()) + [cities[c] for c in cities] + list(chosen.values())))
    out.update(province=prov, city=city, evidence='名称 "%s" 含 "%s"' % (name, " / ".join(words)))
    return out


# ── R3.8 字典里的中文全称 ────────────────────────────────────────────
def judge_name_zh(name: str) -> dict:
    """中文全称按名称判省市。地名要在名称开头或括号里才算；两个省不取，写候选。"""
    reg = load_regions()
    segments = [name] + re.findall(r"[（(]([^）)]*)[）)]", name)
    hits = []   # (省, 市, 原文)
    for seg in segments:
        seg = seg.strip()
        prov = word = None
        for form in sorted(reg["zh_prov"], key=len, reverse=True):
            if seg.startswith(form):
                prov, word, seg = reg["zh_prov"][form], form, seg[len(form):]
                break
        city = None
        for form in sorted(reg["zh_city"], key=len, reverse=True):
            if seg.startswith(form):
                c = reg["zh_city"][form]
                if prov is None or reg["cities"][c]["province"] == prov:
                    city, word = c, (word or "") + form
                    prov = prov or reg["cities"][c]["province"]
                    break
        if prov:
            if city is None and reg["provinces"][prov].get("city_code"):
                city = reg["provinces"][prov]["city_code"]
            hits.append((prov, city, word))
    out = _empty()
    if not hits:
        return out
    if len({h[0] for h in hits}) > 1:
        out["candidates"] = [_cand(p, c, "名称里有两个省的地名") for p, c, _ in hits]
        return out
    cities = {h[1] for h in hits if h[1]}
    out.update(province=hits[0][0], city=next(iter(cities)) if len(cities) == 1 else None,
               evidence='名称 "%s" 含 "%s"' % (name, "、".join(dict.fromkeys(h[2] for h in hits))))
    return out


# ── R7 试验点省份 ────────────────────────────────────────────────────
def _norm_state(value: str) -> str:
    toks = tokens(value)
    reg = load_regions()
    changed = True
    while changed and toks:
        changed = False
        for suf in reg["suffixes"]:
            if len(toks) > len(suf) and tuple(toks[-len(suf):]) == suf:
                toks, changed = toks[:-len(suf)], True
                break
    return " ".join(toks).replace("'", "")


def state_province(state) -> str | None:
    """试验点 state 写法 → 省码：整串精确对省英文名、别名表、非重名地级市拼音。不做模糊匹配。"""
    if not state or not str(state).strip():
        return None
    key = _norm_state(str(state))
    reg = load_regions()
    if key in reg["alias"]:
        return reg["alias"][key]
    code = reg["city_alias"].get(key)
    return reg["cities"][code]["province"] if code else None


def site_provinces(states, cities=None, countries=None) -> tuple[list[str], list[str]]:
    """普查盘成员的 cn_states、cn_cities、countries → (省码去重排序列表, 换不出的 state 写法)。
    state 先换；所有 state 都没换出省的，才用城市到不重名的城市表里对；国家含 Hong Kong、Macau 的加 810000、820000。"""
    reg = load_regions()
    codes, unmapped = set(), []
    for s in states or []:
        code = state_province(s)
        if code:
            codes.add(code)
        else:
            unmapped.append(s)
    if not codes:
        for c in cities or []:
            cc = reg["city_alias"].get(_key(c))
            if cc:
                codes.add(reg["cities"][cc]["province"])
    if "Hong Kong" in (countries or []):
        codes.add(HK)
    if "Macau" in (countries or []):
        codes.add(MO)
    return sorted(codes), unmapped


# ── 申办方属地、字典属地 ──────────────────────────────────────────────
def compute_sponsor(row: dict, review: dict | None) -> dict:
    """一个范围内的申办方行 → 属地结果。先看复核；M7 人核为香港、澳门的直接取；再按名称判；
    M7 靠模型判成香港、澳门而名称里没有地名的，不取，写候选。"""
    out = {"province_code": None, "city_code": None, "region_basis": None, "region_evidence": None,
           "region_ambiguous": False, "region_candidates": [], "dual_hq": False}
    evidence = str(row.get("reviewed_evidence") or "")
    out["dual_hq"] = evidence.startswith(DUAL_HQ_PREFIX)
    judged = judge_name(row["name"])
    out["region_candidates"] = judged["candidates"]
    reviewed_country = row.get("reviewed_country")
    if review:
        out.update(province_code=review["province_code"], city_code=review["city_code"], region_basis="reviewed",
                   region_evidence=review["evidence"], region_ambiguous=False)
    elif reviewed_country in ("HK", "MO"):
        out.update(province_code=HK if reviewed_country == "HK" else MO, region_basis="reviewed",
                   region_evidence=evidence or "M7 人工复核", region_ambiguous=False)
    elif judged["province"]:
        out.update(province_code=judged["province"], city_code=judged["city"], region_basis="name",
                   region_evidence=judged["evidence"], region_ambiguous=judged["ambiguous"])
    elif row["country"] in ("HK", "MO") and not reviewed_country and not judged["candidates"]:
        code = HK if row["country"] == "HK" else MO
        out["region_candidates"] = [_cand(code, None, "M7 模型判为%s，名称里没有地名" % ("香港" if code == HK else "澳门"))]
    return out


def compute_dict(name: str, review: dict | None) -> dict:
    out = {"province_code": None, "city_code": None, "region_basis": None, "region_evidence": None,
           "region_ambiguous": False, "region_candidates": []}
    judged = judge_name_zh(name)
    out["region_candidates"] = judged["candidates"]
    if review:
        out.update(province_code=review["province_code"], city_code=review["city_code"], region_basis="reviewed",
                   region_evidence=review["evidence"])
    elif judged["province"]:
        out.update(province_code=judged["province"], city_code=judged["city"], region_basis="name",
                   region_evidence=judged["evidence"])
    return out


def looks_like_company(name: str) -> bool:
    """字典里像企业的中文全称：带"公司、厂、集团"，不带医院、大学、检验、监督管理。"""
    return bool(CJK.search(name)) and any(w in name for w in ("公司", "厂", "集团")) and \
        not any(w in name for w in ("医院", "大学", "检验", "监督管理"))


def _load_reviews(conn) -> dict:
    return {(r["kind"], r["subject"]): dict(r) for r in conn.execute(text(
        f"SELECT kind, subject, province_code, city_code, evidence FROM atlas_region_reviews LIMIT {ROW_LIMIT}")).mappings()}


def _scope_rows(conn) -> list[dict]:
    """范围内的申办方：M7 的中国申办方判法（census.is_china_sponsor）再加企业。"""
    from core_engine import census

    rows = conn.execute(text(
        "SELECT name_norm, name, lead_class, country, needs_review, known_trials, reviewed_country, reviewed_evidence "
        f"FROM atlas_sponsors WHERE lead_class = 'INDUSTRY' ORDER BY name_norm LIMIT {ROW_LIMIT}")).mappings().all()
    return [dict(r) for r in rows if census.is_china_sponsor(r["country"], r["needs_review"], r["reviewed_country"])]


def _dict_links(conn) -> dict[str, int]:
    """登记名规范化后等于字典 Company 英文别名的规范化、且只对上一条的：规范名 → dict_id。别名表只读 dict_id、name、lang。"""
    from core_engine.objects import normalize_name

    seen: dict[str, set] = {}
    rows = conn.execute(text(
        "SELECT a.dict_id, a.name FROM entity_aliases a JOIN entity_dict d ON d.id = a.dict_id "
        "WHERE d.entity_type = 'Company' AND NOT d.is_deleted AND NOT a.is_deleted AND a.lang = 'en' "
        f"LIMIT {ROW_LIMIT}")).all()
    for dict_id, name in rows:
        norm = normalize_name(name, org=True)
        if norm:
            seen.setdefault(norm, set()).add(dict_id)
    return {n: next(iter(ids)) for n, ids in seen.items() if len(ids) == 1}


def recompute(engine, census_id: str = "cn_drug_trials", write_files: bool = True, out_dir: Path = Path("/data/tmp")) -> dict:
    """R2、R2a、R3、R5：重算 atlas_sponsor_regions（范围外的行删掉）和 atlas_org_regions，一个事务；再写两个 CSV。"""
    from core_engine import census

    started = time.time()
    with engine.begin() as conn:
        pull_id = census._latest_ok_pull(conn, census_id)
        if pull_id is None:
            raise LookupError("no_ok_pull")
        reviews = _load_reviews(conn)
        rows = _scope_rows(conn)
        links = _dict_links(conn)
        results = [compute_sponsor(r, reviews.get(("sponsor", r["name_norm"]))) for r in rows]
        batch = [{"n": r["name_norm"], "dict_id": links.get(r["name_norm"]),
                  **{k: (json.dumps(v, ensure_ascii=False) if k == "region_candidates" else v) for k, v in res.items()}}
                 for r, res in zip(rows, results)]
        conn.execute(text("DELETE FROM atlas_sponsor_regions WHERE name_norm <> ALL(:n)"), {"n": [b["n"] for b in batch]})
        for i in range(0, len(batch), 1000):
            conn.execute(text(
                "INSERT INTO atlas_sponsor_regions (name_norm, province_code, city_code, region_basis, region_evidence, "
                "region_ambiguous, region_candidates, dict_id, dual_hq, computed_at) VALUES (:n, :province_code, :city_code, "
                ":region_basis, :region_evidence, :region_ambiguous, CAST(:region_candidates AS jsonb), :dict_id, :dual_hq, NOW()) "
                "ON CONFLICT (name_norm) DO UPDATE SET province_code = EXCLUDED.province_code, city_code = EXCLUDED.city_code, "
                "region_basis = EXCLUDED.region_basis, region_evidence = EXCLUDED.region_evidence, "
                "region_ambiguous = EXCLUDED.region_ambiguous, region_candidates = EXCLUDED.region_candidates, "
                "dict_id = EXCLUDED.dict_id, dual_hq = EXCLUDED.dual_hq, computed_at = NOW()"), batch[i:i + 1000])
        # 字典一侧：中文企业全称
        names = conn.execute(text(
            "SELECT id, canonical_data->>'name' AS name FROM entity_dict WHERE entity_type = 'Company' AND NOT is_deleted "
            f"LIMIT {ROW_LIMIT}")).all()
        dict_rows = [(i, n) for i, n in names if n and looks_like_company(n)]
        dbatch = []
        for dict_id, name in dict_rows:
            res = compute_dict(name, reviews.get(("dict", str(dict_id))))
            dbatch.append({"d": dict_id, **{k: (json.dumps(v, ensure_ascii=False) if k == "region_candidates" else v)
                                              for k, v in res.items()}})
        conn.execute(text("DELETE FROM atlas_org_regions WHERE dict_id <> ALL(:d)"), {"d": [b["d"] for b in dbatch] or [0]})
        for i in range(0, len(dbatch), 1000):
            conn.execute(text(
                "INSERT INTO atlas_org_regions (dict_id, province_code, city_code, region_basis, region_evidence, "
                "region_ambiguous, region_candidates, computed_at) VALUES (:d, :province_code, :city_code, :region_basis, "
                ":region_evidence, :region_ambiguous, CAST(:region_candidates AS jsonb), NOW()) "
                "ON CONFLICT (dict_id) DO UPDATE SET province_code = EXCLUDED.province_code, city_code = EXCLUDED.city_code, "
                "region_basis = EXCLUDED.region_basis, region_evidence = EXCLUDED.region_evidence, "
                "region_ambiguous = EXCLUDED.region_ambiguous, region_candidates = EXCLUDED.region_candidates, "
                "computed_at = NOW()"), dbatch[i:i + 1000])
    out = {"pull_id": pull_id, "region_version": load_regions()["version"], "in_scope": len(rows),
           "with_province": sum(1 for r in results if r["province_code"]),
           "by_basis": dict(Counter(r["region_basis"] or "none" for r in results)),
           "ambiguous": sum(r["region_ambiguous"] for r in results),
           "candidates_only": sum(1 for r in results if not r["province_code"] and r["region_candidates"]),
           "dual_hq": sum(r["dual_hq"] for r in results), "dict_linked": sum(1 for r in rows if r["name_norm"] in links),
           "dict_regions": len(dbatch), "dict_with_province": sum(1 for b in dbatch if b["province_code"]),
           "files": None}
    if write_files:
        review_csv, review_rows = write_review_csv(rows, results, pull_id, out_dir)
        unmapped_csv, unmapped_n = write_unmapped_csv(engine, pull_id, out_dir)
        out["files"] = {"review": str(review_csv), "review_rows": review_rows, "unmapped": str(unmapped_csv),
                        "unmapped_kinds": unmapped_n}
    out["seconds"] = round(time.time() - started, 1)
    return out


def write_review_csv(rows, results, pull_id: int, out_dir: Path = Path("/data/tmp")):
    """/data/tmp/region-review-<pull_id>.csv：省为空或 region_ambiguous 为真的名，按名下试验数从多到少，带候选。"""
    items = [(r, res) for r, res in zip(rows, results) if res["province_code"] is None or res["region_ambiguous"]]
    items.sort(key=lambda x: (-x[0]["known_trials"], x[0]["name_norm"]))
    path = out_dir / f"region-review-{pull_id}.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["name", "known_trials", "province", "city", "basis", "ambiguous", "dual_hq", "candidates", "reason"])
        for r, res in items:
            cand = "; ".join((province_name(c["province_code"]) or "?") + (city_name(c["city_code"]) or "")
                             for c in res["region_candidates"])
            reason = "; ".join(dict.fromkeys(c["reason"] for c in res["region_candidates"]))
            w.writerow([r["name"], r["known_trials"], province_name(res["province_code"]) or "",
                        city_name(res["city_code"]) or "", res["region_basis"] or "", res["region_ambiguous"],
                        res["dual_hq"], cand, reason])
    return path, len(items)


def _snapshot_members(engine, pull_id: int):
    with engine.connect() as conn:
        conn.execute(text("SET LOCAL statement_timeout = 60000"))
        return conn.execute(text(
            "SELECT nct, countries, cn_states, cn_cities FROM atlas_census_members WHERE pull_id = :p "
            f"ORDER BY nct LIMIT {ROW_LIMIT}"), {"p": pull_id}).mappings().all()


def write_unmapped_csv(engine, pull_id: int, out_dir: Path = Path("/data/tmp")):
    """/data/tmp/region-site-unmapped-<pull_id>.csv：换不出省的 state 写法和出现次数。"""
    count = Counter()
    for m in _snapshot_members(engine, pull_id):
        for s in site_provinces(m["cn_states"], m["cn_cities"], m["countries"])[1]:
            count[s] += 1
    path = out_dir / f"region-site-unmapped-{pull_id}.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["state", "trials"])
        w.writerows(count.most_common())
    return path, len(count)


def sites_check(engine, census_id: str = "cn_drug_trials") -> dict:
    """A6：有省份写法的试验数、全部写法都换成代码的试验数、换不出的写法前 20 个；另报有中国试验点而 state 为空的试验数。"""
    from core_engine import census

    with engine.connect() as conn:
        pull_id = census._latest_ok_pull(conn, census_id)
    if pull_id is None:
        raise LookupError("no_ok_pull")
    with_state = all_mapped = china_no_state = rescued_by_city = 0
    count = Counter()
    for m in _snapshot_members(engine, pull_id):
        codes, unmapped = site_provinces(m["cn_states"], m["cn_cities"], m["countries"])
        if m["cn_states"]:
            with_state += 1
            all_mapped += not unmapped
            count.update(unmapped)
        elif "China" in (m["countries"] or []):
            china_no_state += 1
            rescued_by_city += bool(codes)
    return {"pull_id": pull_id, "trials_with_state_text": with_state, "trials_all_states_mapped": all_mapped,
            "china_trials_without_state": china_no_state, "of_which_province_from_city": rescued_by_city,
            "unmapped_top20": count.most_common(20),
            "probe": {"Shanxi": state_province("Shanxi"), "Shaanxi": state_province("Shaanxi"),
                      "Please Select": state_province("Please Select")}}


# ── 复核 ──────────────────────────────────────────────────────────────
class ReviewError(Exception):
    def __init__(self, code):
        self.code = code


def review(engine, name=None, dict_id=None, province=None, city=None, evidence=None, clear=False) -> dict:
    """R5：写复核结论（kind sponsor 按登记规范名、dict 按字典编号），再重算（不写 CSV）。--clear 撤销。"""
    from core_engine.objects import normalize_name

    if (name is None) == (dict_id is None):
        raise ReviewError("invalid_args")
    kind, subject = ("sponsor", normalize_name(name, org=True)) if name is not None else ("dict", str(int(dict_id)))
    if not clear:
        if not (evidence or "").strip() or not province or not valid_place(province, city):
            raise ReviewError("invalid_args")
    with engine.begin() as conn:
        if kind == "sponsor":
            if not conn.execute(text("SELECT 1 FROM atlas_sponsors WHERE name_norm = :n"), {"n": subject}).first():
                raise ReviewError("no_such_sponsor")
            if not any(r["name_norm"] == subject for r in _scope_rows(conn)):
                raise ReviewError("not_in_scope")
        else:
            row = conn.execute(text("SELECT canonical_data->>'name' FROM entity_dict WHERE id = :i AND entity_type = 'Company' "
                                    "AND NOT is_deleted"), {"i": int(subject)}).first()
            if not row or not looks_like_company(row[0] or ""):
                raise ReviewError("no_such_dict")
        if clear:
            conn.execute(text("DELETE FROM atlas_region_reviews WHERE kind = :k AND subject = :s"), {"k": kind, "s": subject})
        else:
            conn.execute(text(
                "INSERT INTO atlas_region_reviews (kind, subject, province_code, city_code, evidence) "
                "VALUES (:k, :s, :p, :c, :e) ON CONFLICT (kind, subject) DO UPDATE SET province_code = EXCLUDED.province_code, "
                "city_code = EXCLUDED.city_code, evidence = EXCLUDED.evidence, created_at = NOW()"),
                {"k": kind, "s": subject, "p": province, "c": city or None, "e": evidence.strip()})
    out = recompute(engine, write_files=False)
    table = "atlas_sponsor_regions" if kind == "sponsor" else "atlas_org_regions"
    key = "name_norm" if kind == "sponsor" else "dict_id"
    with engine.connect() as conn:
        row = conn.execute(text(f"SELECT province_code, city_code, region_basis, region_evidence FROM {table} WHERE {key} = :s"),
                           {"s": subject if kind == "sponsor" else int(subject)}).mappings().first()
    return {"kind": kind, "subject": subject, "cleared": clear, "now": dict(row) if row else None,
            "in_scope": out["in_scope"]}


# ── 载入检查、覆盖率 ──────────────────────────────────────────────────
def describe() -> dict:
    reg = load_regions()
    return {"version": reg["version"], "provinces": len(reg["provinces"]), "cities": len(reg["cities"]),
            "state_aliases": len(reg["alias"]),
            "ambiguous": {k: [f"{province_name(reg['cities'][c]['province'])}{reg['cities'][c]['zh']}" for c in v]
                          for k, v in sorted(reg["ambiguous"].items())},
            "defaults": reg["defaults"]}


def coverage(engine) -> dict:
    """A2 的四个数，和第一批要贴给主人的那张表（按法人、按名称，未按集团归并，不是位置表）。"""
    with engine.connect() as conn:
        conn.execute(text("SET LOCAL statement_timeout = 30000"))
        a2 = conn.execute(text(
            "SELECT count(*) FILTER (WHERE r.province_code IS NOT NULL), count(*), "
            "sum(s.known_trials) FILTER (WHERE r.province_code IS NOT NULL), sum(s.known_trials) "
            "FROM atlas_sponsor_regions r JOIN atlas_sponsors s USING (name_norm)")).one()
        table = conn.execute(text(
            "SELECT r.province_code, count(*), sum(s.known_trials) FROM atlas_sponsor_regions r "
            "JOIN atlas_sponsors s USING (name_norm) GROUP BY 1 ORDER BY 3 DESC NULLS LAST LIMIT 40")).all()
    return {"caption": "按法人、按名称，未按集团归并，不是位置表",
            "a2": {"with_province": a2[0], "sponsors": a2[1], "trials_with_province": a2[2], "trials": a2[3],
                   "sponsor_ratio": round(a2[0] / a2[1], 3) if a2[1] else None,
                   "trial_ratio": round(a2[2] / a2[3], 3) if a2[3] else None},
            "by_province": [{"province": province_name(p) or "未知", "sponsors": n, "trials": t} for p, n, t in table]}


# ── 查询口用 ──────────────────────────────────────────────────────────
def get_sponsor_region(name: str, engine=None) -> dict | None:
    from core_engine.objects import normalize_name
    from db.session import get_engine

    with (engine or get_engine()).connect() as conn:
        row = conn.execute(text(
            "SELECT s.name, r.* FROM atlas_sponsor_regions r JOIN atlas_sponsors s USING (name_norm) WHERE r.name_norm = :n"),
            {"n": normalize_name(name, org=True)}).mappings().first()
    if not row:
        return None
    d = dict(row)
    d["computed_at"] = d["computed_at"].isoformat() if d.get("computed_at") else None
    d["province_name"], d["city_name"] = province_name(d["province_code"]), city_name(d["city_code"])
    return d


# ── 命令行 ────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m core_engine.regions")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("load")
    sub.add_parser("coverage")
    rc = sub.add_parser("recompute")
    rc.add_argument("--census", default="cn_drug_trials")
    sc = sub.add_parser("sites")
    sc.add_argument("--check", action="store_true", required=True)
    sc.add_argument("--census", default="cn_drug_trials")
    rv = sub.add_parser("review")
    rv.add_argument("--name")
    rv.add_argument("--dict-id", type=int)
    rv.add_argument("--province")
    rv.add_argument("--city")
    rv.add_argument("--evidence")
    rv.add_argument("--clear", action="store_true")
    args = parser.parse_args(argv)
    try:
        load_regions()
    except ValueError as e:
        print(json.dumps({"error": "regions_invalid", "detail": str(e)}, ensure_ascii=False))
        return 2
    if args.command == "load":
        print(json.dumps(describe(), ensure_ascii=False))
        return 0
    from db.session import get_engine

    engine = get_engine()
    try:
        if args.command == "coverage":
            print(json.dumps(coverage(engine), ensure_ascii=False))
        elif args.command == "recompute":
            print(json.dumps(recompute(engine, args.census), ensure_ascii=False))
        elif args.command == "sites":
            print(json.dumps(sites_check(engine, args.census), ensure_ascii=False))
        else:
            print(json.dumps(review(engine, args.name, args.dict_id, args.province, args.city, args.evidence, args.clear),
                             ensure_ascii=False))
        return 0
    except LookupError:
        print(json.dumps({"error": "no_ok_pull"}))
        return 1
    except ReviewError as e:
        print(json.dumps({"error": e.code}, ensure_ascii=False))
        return 2 if e.code == "invalid_args" else 1


if __name__ == "__main__":
    sys.exit(main())
