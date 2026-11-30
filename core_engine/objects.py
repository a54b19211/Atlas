"""
对象和说法（S1）：从 fabric 读 ClinicalTrials 版本，建 trial / org / drug 对象，追加说法。表在 V019。

一次 sync_trials(version_ids)：
  1. GET /api/fabric/versions?version_ids=..  每次最多 100 个。
  2. 每个 clinicaltrials 版本：trial 按 NCT 号；org 按规范化的申办方名（registry_name）；
     drug 按研发代号（dev_code，像 ABC-123、ISM001-055）或规范化的干预名（name）。
  3. 追加说法 trial.phase / trial.status / trial.sponsor / trial.studies / trial.site_countries（method=registry，quote 是原文）；
     和这个对象这个谓词最新一条一样（值和方法都一样）就不追加，所以可以重复调用。
  4. org.country：登记库没有申办方国家，按名问一次模型（atlas_org_country_cache），记 method=model。
清库（M40）：python -m core_engine.objects reset --dry-run | --confirm，见文件末尾的 reset。
按登记号同步（M41-R7）：python -m core_engine.objects sync-ncts NCT... ，见 sync_ncts。
"""
import json
import re
import unicodedata
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import httpx
from loguru import logger
from sqlalchemy import text

from config.settings import APP

DRUG_TYPES = {"DRUG", "BIOLOGICAL", "COMBINATION_PRODUCT", "GENETIC"}
ORG_SUFFIXES = {"inc", "ltd", "co", "llc", "corp", "corporation", "limited", "company", "plc", "gmbh", "sa", "ag", "bv"}
DEV_CODE = re.compile(r"^[A-Z]{1,6}[- ]?[A-Z]?\d{2,7}(?:[- ]\d{1,4})?[A-Z]?$")
LLM_WORKERS = 4


# ── 规范化 ────────────────────────────────────────────────────────────
def normalize_name(name: str, org: bool = False) -> str:
    """全角转半角、小写、标点变空格、合并空格；机构名再去掉结尾的 Inc / Co., Ltd 之类。"""
    s = unicodedata.normalize("NFKC", name or "").lower()
    s = re.sub(r"[\W_]+", " ", s).strip()
    words = s.split()
    while org and len(words) > 1 and words[-1] in ORG_SUFFIXES:
        words.pop()
    return " ".join(words)


def dev_code(name: str) -> str:
    """像研发代号就返回去掉横杠空格的大写代号（ISM001-055 → ISM001055），否则空串。"""
    s = unicodedata.normalize("NFKC", name or "").strip().upper()
    return re.sub(r"[- ]", "", s) if DEV_CODE.match(s) else ""


def drug_key(name: str) -> tuple[str, str]:
    code = dev_code(name)
    return ("dev_code", code) if code else ("name", normalize_name(name))


def object_id(kind: str, scheme: str, value: str) -> str:
    return f"{kind}:{scheme}:{value}"


def same_claim(latest: dict | None, new: dict) -> bool:
    """最新一条和要加的值、方法都一样，就不追加（版本号不同不算变化）。
    M10-R2：要加的说法带 source_date 时，最新一条也已有 source_date 才算一样；最新一条没有，就追加一条带日期的。
    要加的说法本身没有日期（模型判的、人工复核的）沿用原规则。"""
    if not latest or latest["value"] != new["value"] or latest["method"] != new["method"]:
        return False
    return new.get("source_date") is None or latest.get("source_date") is not None


# ── 药名：研发代号和通用名清洗（M10-R4、R5）──────────────────────────────
DRUG_WORDS_FILE = Path(__file__).resolve().parents[1] / "ontology" / "drug_words.json"
TEST_DRUG_TYPES = {"DRUG", "BIOLOGICAL", "GENETIC"}
# 代号片段（M10-R4，11-30 收紧）：1–6 个字母 + 数字；前后不能紧挨字母数字，前面也不能紧挨连字符。三种写法：
#   字母数字连着：YL201、HSK47388；前面紧挨着"2–6 个大写字母加连字符"的，这一段算进代号：SHR-A1811 → SHRA1811、TQ-B3525；
#   连字符隔开：HMPL-306、PF-07220060；
#   空格隔开：字母部分必须全大写且不少于 2 个字母（QL 1101、BAY 86-5321）；and 800mg、Vitamin D 3000 这类不算。
# 数字部分一般 2–7 位；字母部分不少于 2 个字母时放宽到 9 位（PF-07220060、JNJ-77242113）；单个字母加 8 位数字不认（H31022111 是批准文号）。
# 后缀只认两种：紧贴着的 1–2 个字母（TPN171H）或连字符加 1–4 位数字（NNC0487-0111）；空格后面的数字一律不算（HMPL-306 100 mg）。
# 11-30 补：前缀和单个大写字母加数字之间隔着空格、或"连字符加空格"的，也算进代号（SHR A1811、SHR- A1811 → SHRA1811，和 SHR-A1811 一样）；
# 但前缀是给药方式这类词的（IV A123）不并，前缀词表在 drug_words.json 的 not_prefixes，被排除时只取后面那段（A123）。
DEV_CODE_FRAGMENT = re.compile(
    r"(?<![A-Za-z0-9-])"
    r"(?:[A-Z]{2,6}[ ]\d{2,9}"
    r"|(?P<loose>[A-Z]{2,6})(?:-[ ]|[ ])(?P<body>[A-Z]\d{2,7})"
    r"|(?:[A-Z]{2,6}-)?(?:[A-Za-z]{2,6}\d{2,9}|[A-Za-z]\d{2,7})"
    r"|(?:[A-Za-z]{2,6}-\d{2,9}|[A-Za-z]-\d{2,7}))"
    r"(?:-\d{1,4}|[A-Za-z]{1,2})?(?![A-Za-z0-9])")


def load_drug_words(path: Path = DRUG_WORDS_FILE) -> dict:
    """读 ontology/drug_words.json：{version, tail_words, tail_patterns}（G2：词表不写死在代码里）。"""
    doc = json.loads(path.read_text(encoding="utf-8"))
    return {"version": doc["version"], "tail_words": doc["tail_words"], "tail_patterns": doc["tail_patterns"],
            "not_codes": doc.get("not_codes", {}), "not_prefixes": doc.get("not_prefixes", {}).get("words", []),
            "mutation_genes": doc.get("mutation_genes", {}).get("words", []),
            "regimens": doc.get("regimens", {}).get("words", []), "non_drugs": doc.get("non_drugs", {}).get("words", [])}


def _tail_regex(words: dict) -> re.Pattern:
    alts = [re.escape(w) for w in sorted(words["tail_words"], key=len, reverse=True)] + list(words["tail_patterns"])
    return re.compile(r"(?:^|\s)(?:" + "|".join(alts) + r")$")


@lru_cache(maxsize=4)
def _mutation_regex(genes: tuple[str, ...]) -> re.Pattern:
    """常见突变基因 ＋（可隔着连字符或空格）＋"一个字母、数字、一个字母"的突变写法（V600E、G12D、L858R、T790M）。"""
    alts = "|".join(re.escape(g) for g in sorted(genes, key=len, reverse=True))
    return re.compile(rf"(?<![A-Za-z0-9])(?:{alts})(?:[- ]{{1,2}})?[A-Za-z]\d{{1,4}}[A-Za-z](?![A-Za-z0-9])", re.IGNORECASE)


def find_dev_codes(name: str, words: dict | None = None) -> list[tuple[str, str]]:
    """名称里的研发代号：[(去掉连字符和空格的大写代号, 名称里的写法)]，按出现顺序、去重。
    先把"dose 加数字"这类尾词模式去掉再找，免得 Dose 10 被当成代号。"""
    words = words or load_drug_words()
    s = unicodedata.normalize("NFKC", name or "")
    for pat in words["tail_patterns"]:
        s = re.sub(r"(?i)(?<![A-Za-z0-9])(?:" + pat + r")(?![A-Za-z0-9])", " ", s)
    if words.get("mutation_genes"):  # 基因符号加突变名（BRAF V600E）不是代号：两头都不取，药名退回按通用名处理
        s = _mutation_regex(tuple(words["mutation_genes"])).sub(" ", s)
    not_letters = {x.upper() for x in words.get("not_codes", {}).get("letters", [])}
    not_fragments = {x.upper() for x in words.get("not_codes", {}).get("fragments", [])}
    not_prefixes = {x.upper() for x in words.get("not_prefixes", [])}
    out: dict[str, str] = {}
    for m in DEV_CODE_FRAGMENT.finditer(s):
        text_ = m.group(0)
        if m.group("body"):  # 前缀加空格加字母数字：后面那段本身是 not_codes 里的（FDG F18 里的 F18），整个不当代号
            body = m.group("body").upper()
            if body in not_fragments or re.match(r"[A-Z]*", body).group(0) in not_letters:
                continue
        if m.group("loose") and m.group("loose") in not_prefixes:  # 前面是给药方式这类词：不并，只取后面那段
            text_ = m.group("body") + text_[m.end("body") - m.start():]
        code = re.sub(r"[- ]", "", text_).upper()
        letters = re.match(r"[A-Z]*", code).group(0)  # 数字前面的字母部分（SHR-A1811 是 SHRA）
        if code in not_fragments or letters in not_letters:  # 不是代号的表（drug_words.json 的 not_codes）：退回按名称认
            continue
        out.setdefault(code, text_)
    return list(out.items())


def clean_generic_name(name: str, words: dict | None = None) -> str:
    """没有代号的药：规范化名，再去掉结尾的尾词（可连续去几个）；去光了返回空串。"""
    words = words or load_drug_words()
    tail, s = _tail_regex(words), normalize_name(name)
    while True:
        t = tail.sub("", s).strip()
        if t == s or not t:
            return s if t == s else ""
        s = t


SPLIT_RE = re.compile(r"\s*[+;]\s*|\s+(?:and|plus|combined\s+with)\s+", re.IGNORECASE)
PAREN_RE = re.compile(r"\(([^()]*)\)")


def _single_token(text_: str) -> bool:
    """括号里单独成一个药名的写法：一个词（字母数字连字符），至少连着 3 个字母（Apatinib、SHR-1210）；剂量（100mg）、（I）、多个词的（Vero Cell）都不算。"""
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-/.]*", text_)) and bool(re.search(r"[A-Za-z]{3}", text_))


def _abbreviation(text_: str) -> bool:
    """括号里全大写、只有字母的缩写（AZA、TMZ、HAIC、cCRT 以外的 2–6 个大写字母）：是前面那个名字的简称，不是另一个药。"""
    return bool(re.fullmatch(r"[A-Z]{2,6}", text_))


def split_drug_names(name: str) -> list[str]:
    """一格里写了几个药的拆开（M10 补丁）：按加号、分号、and、plus、combined with 拆；括号里是一个单独的药名的另算一段
    （Rivoceranib (Apatinib) → Rivoceranib、Apatinib）；括号里全大写的简称（Azacitidine (AZA)）不另算；斜杠不拆（PD-1/CTLA-4 是一个药）；没有字母的段（7+3 里的 7、3）丢掉。"""
    s, extra = name or "", []
    while True:
        changed = False

        def take(m):
            nonlocal changed
            parts = [p.strip() for p in SPLIT_RE.split(m.group(1)) if p.strip()]
            if parts and all(_single_token(p) or _abbreviation(p) for p in parts):
                extra.extend(p for p in parts if not _abbreviation(p))  # 简称整个丢掉，前面的名字照旧
                changed = True
                return " "
            return m.group(0)

        s2 = PAREN_RE.sub(take, s)
        if not changed:
            break
        s = s2
    parts = [p.strip(" ,") for p in SPLIT_RE.split(s)]
    return [p for p in parts + extra if re.search(r"[A-Za-z]", p)]


def _phrase_regex(phrases: list[str]) -> re.Pattern | None:
    norm = sorted({normalize_name(x) for x in phrases if normalize_name(x)}, key=len, reverse=True)
    return re.compile(r"(?:^| )(?:" + "|".join(re.escape(x) for x in norm) + r")(?: |$)") if norm else None


def test_drugs_of(facts: dict, words: dict | None = None) -> tuple[list[dict], bool]:
    """试验组药（M10-R3）：(药对象列表, arm_unknown)。
    取 type 为 EXPERIMENTAL 的臂的 interventionNames（形如 `Drug: HMPL-306 Regimen`），去掉冒号前的类型；只留干预类型为
    DRUG、BIOLOGICAL、GENETIC 的（类型先按 facts.interventions 里同名的那项，没有就看冒号前的）；名称里是 placebo、放疗、手术这类不是药的写法的去掉；一格里写了几个药的拆开（见 split_drug_names）；化疗方案缩写不建药对象。
    没有 EXPERIMENTAL 臂：退回全部这三类干预，arm_unknown 为真。名称里有研发代号按 dev_code 认（一个名称几个代号就几个药），
    没有按清洗后的通用名认。"""
    words = words or load_drug_words()
    ivs = [iv or {} for iv in facts.get("interventions") or []]
    type_of = {iv.get("name"): str(iv.get("type") or "").upper() for iv in ivs if iv.get("name")}
    names, arm_unknown = [], False
    arms = [a or {} for a in facts.get("arm_groups") or [] if (a or {}).get("type") == "EXPERIMENTAL"]
    if arms:
        for arm in arms:
            for full in arm.get("interventionNames") or []:
                prefix, _, rest = full.partition(":")
                name = (rest if _ else full).strip()
                kind = type_of.get(name) or (prefix.strip().upper() if _ else "")
                if kind in TEST_DRUG_TYPES:
                    names.append(name)
    else:
        arm_unknown = True
        names = [iv["name"] for iv in ivs if iv.get("name") and str(iv.get("type") or "").upper() in TEST_DRUG_TYPES]
    drugs: dict[str, dict] = {}
    non_drug = _phrase_regex(words.get("non_drugs", []))  # 放疗、手术、安慰剂、支持治疗、标准治疗这类：不是药
    regimens = {normalize_name(x) for x in words.get("regimens", [])}  # R-CHOP、FOLFOX 这类化疗方案缩写：不是一个药
    for full_name in names:
        for name in split_drug_names(full_name):
            if non_drug and non_drug.search(normalize_name(name)):
                continue
            generic = clean_generic_name(name, words)
            if not generic or generic in regimens or not re.search(r"[A-Za-z]", generic):  # 去光了、方案缩写、没有字母（7+3 里的 3）
                continue
            codes = find_dev_codes(name, words)
            if codes:
                for code, fragment in codes:
                    oid = object_id("drug", "dev_code", code)
                    drugs.setdefault(oid, {"object_id": oid, "kind": "drug", "id_scheme": "dev_code", "id_value": code,
                                           "name": name if len(codes) == 1 else fragment})
                continue
            oid = object_id("drug", "name", generic)
            drugs.setdefault(oid, {"object_id": oid, "kind": "drug", "id_scheme": "name", "id_value": generic,
                                   "name": name})
    return sorted(drugs.values(), key=lambda d: d["object_id"]), arm_unknown


def _day(value) -> str | None:
    """YYYY-MM-DD 的日期文本；不是日期返回 None。"""
    s = str(value or "")[:10]
    return s if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else None


# ── 一个版本 → 对象和说法（纯函数，不连库） ──────────────────────────────
def trial_plan(item: dict) -> dict | None:
    """fabric 版本条目 → {trial, org, drugs, claims, countries}；不是 CT 试验返回 None。"""
    if item.get("source_id") != "clinicaltrials":
        return None
    facts = item.get("facts") or {}
    nct = str(facts.get("trial_id") or item.get("source_record_id") or "").strip().upper()
    if not re.fullmatch(r"NCT\d{8}", nct):
        return None
    vid = item["version_id"]
    trial = {"object_id": object_id("trial", "nct", nct), "kind": "trial", "id_scheme": "nct", "id_value": nct,
             "name": str(facts.get("official_title") or item.get("title") or "")}
    claims = []
    phase = facts.get("phase")
    if isinstance(phase, list) and phase:
        claims.append({"predicate": "trial.phase", "value": phase, "quote": ", ".join(phase)})
    if isinstance(facts.get("status"), str):
        claims.append({"predicate": "trial.status", "value": facts["status"], "quote": facts["status"]})

    org = None
    lead = facts.get("lead_sponsor")
    sponsor = lead.get("name") if isinstance(lead, dict) else None
    if sponsor and normalize_name(sponsor, org=True):
        norm = normalize_name(sponsor, org=True)
        org = {"object_id": object_id("org", "registry_name", norm), "kind": "org", "id_scheme": "registry_name",
               "id_value": norm, "name": sponsor}
        claims.append({"predicate": "trial.sponsor", "value": {"object_id": org["object_id"], "name": sponsor},
                       "quote": sponsor})

    drugs = {}
    for iv in facts.get("interventions") or []:
        iv = iv or {}
        name = iv.get("name") or ""
        if (iv.get("type") or "").upper() not in DRUG_TYPES or "placebo" in name.lower():
            continue
        scheme, value = drug_key(name)
        if value:
            oid = object_id("drug", scheme, value)
            drugs.setdefault(oid, {"object_id": oid, "kind": "drug", "id_scheme": scheme, "id_value": value,
                                   "name": name})
    if drugs:
        drug_list = sorted(drugs.values(), key=lambda d: d["object_id"])
        claims.append({"predicate": "trial.studies",
                       "value": [{"object_id": d["object_id"], "name": d["name"]} for d in drug_list],
                       "quote": "; ".join(d["name"] for d in drug_list)})

    countries = sorted({loc.get("country") for loc in facts.get("locations") or [] if (loc or {}).get("country")})
    # M7-R2：试验点国家，值是排序去重的国家名列表，没有试验点是空列表
    claims.append({"predicate": "trial.site_countries", "value": countries, "quote": ", ".join(countries)})

    extra = []  # M10：试验组药对象、适应症对象（和 trial.studies 的药对象一起建，已有的不动）
    test_drugs, arm_unknown = test_drugs_of(facts)  # M10-R3 到 R5
    extra += test_drugs
    claims.append({"predicate": "trial.test_drugs",
                   "value": {"drugs": [{"object_id": d["object_id"], "name": d["name"]} for d in test_drugs],
                             "arm_unknown": arm_unknown},
                   "quote": "; ".join(d["name"] for d in test_drugs)})
    conditions = {}  # M10-R6：适应症对象来自 facts.condition_mesh（每项 {id, term}）
    for m in facts.get("condition_mesh") or []:
        mid, term = str((m or {}).get("id") or "").strip(), str((m or {}).get("term") or "").strip()
        if mid:
            oid = object_id("condition", "mesh", mid)
            conditions.setdefault(oid, {"object_id": oid, "kind": "condition", "id_scheme": "mesh", "id_value": mid,
                                        "name": term})
    extra += conditions.values()
    # 没有 MeSH 号：值是空列表，登记库原来写的适应症文字记在 quote 里
    text_conditions = "; ".join(str(c) for c in facts.get("conditions") or [])
    claims.append({"predicate": "trial.conditions",
                   "value": [{"object_id": c["object_id"], "term": c["name"]} for c in conditions.values()],
                   "quote": "; ".join(c["name"] for c in conditions.values()) if conditions else text_conditions})
    published = item.get("source_published_at") or {}  # M10-R7：首次公布日
    posted = _day(published.get("value"))
    if posted and published.get("meaning", "registry_first_posted") == "registry_first_posted":
        claims.append({"predicate": "trial.first_posted", "value": posted, "quote": posted, "event_date": posted})

    source_date = _day((item.get("source_updated_at") or {}).get("value"))  # M10-R1：登记更新公布日
    for c in claims:
        c.update(subject_id=trial["object_id"], method="registry", version_id=vid, source_date=source_date)
    return {"version_id": vid, "nct": nct, "trial": trial, "org": org, "drugs": list(drugs.values()),
            "extra": extra, "claims": claims, "countries": countries}


# ── fabric 和模型 ─────────────────────────────────────────────────────
def fetch_versions(version_ids: list[str]) -> tuple[list[dict], list[str]]:
    items, missing = [], []
    headers = {"Authorization": f"Bearer {APP.FABRIC_READ_TOKEN}"}
    with httpx.Client(base_url=APP.FABRIC_API_URL, headers=headers, timeout=60) as client:
        for i in range(0, len(version_ids), 100):
            r = client.get("/api/fabric/versions", params={"version_ids": ",".join(version_ids[i:i + 100])})
            r.raise_for_status()
            items += r.json().get("items", [])
            missing += r.json().get("missing", [])
    return items, missing


def fetch_current_versions(ncts: list[str]) -> dict[str, str]:
    """登记号 → fabric 里这个登记现行版本的版本号：GET /api/fabric/records（clinicaltrials、mode=current、截止时间是现在），
    每次最多 100 个登记号；fabric 里没有的登记号不在返回里。"""
    headers = {"Authorization": f"Bearer {APP.FABRIC_READ_TOKEN}"}
    found = {}
    with httpx.Client(base_url=APP.FABRIC_API_URL, headers=headers, timeout=60) as client:
        for i in range(0, len(ncts), 100):
            r = client.get("/api/fabric/records", params={
                "source_id": "clinicaltrials", "is_demo": "false", "mode": "current", "limit": 100,
                "cutoff": datetime.now(timezone.utc).isoformat(), "source_record_ids": ncts[i:i + 100]})
            r.raise_for_status()
            found.update({v["source_record_id"]: v["version_id"] for v in r.json().get("items", [])})
    return found


COUNTRY_PROMPT = """临床试验申办方：{name}
这个试验的研究中心所在国家（仅供参考，不等于申办方国家）：{countries}
问：这个机构总部在哪个国家？只输出 JSON：{{"country": "ISO 3166-1 两位大写代码，拿不准就写 unknown", "reason": "一句话理由"}}"""


def ask_country(name: str, countries: list[str]) -> dict:
    """问一次模型；失败或答不出都记 unknown。"""
    from core_engine.cloud_api_client import qwen_extract_structured

    out = qwen_extract_structured(COUNTRY_PROMPT.format(name=name, countries=", ".join(countries) or "未知"),
                                  system_prompt="你是医药行业机构信息助手。直接输出纯 JSON，不要解释。")
    country = str(out.get("country") or "unknown").strip()
    country = country.upper() if re.fullmatch(r"[A-Za-z]{2}", country) else "unknown"
    return {"country": country, "reason": str(out.get("reason") or "")[:300], "model": APP.LLM_MODEL_NAME}


# ── 写库 ──────────────────────────────────────────────────────────────
def _upsert_object(conn, obj: dict):
    conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) "
                      "VALUES (:object_id, :kind, :id_scheme, :id_value, :name) ON CONFLICT (object_id) DO NOTHING"), obj)


def _latest(conn, subject_id: str, predicate: str) -> dict | None:
    row = conn.execute(text("SELECT value, method, source_date FROM atlas_claims WHERE subject_id=:s AND predicate=:p "
                            "ORDER BY claim_id DESC LIMIT 1"), {"s": subject_id, "p": predicate}).mappings().first()
    return dict(row) if row else None


def append_claim(conn, claim: dict) -> bool:
    if same_claim(_latest(conn, claim["subject_id"], claim["predicate"]), claim):
        return False
    conn.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method, version_id, quote, event_date, "
                      "source_date) VALUES (:subject_id, :predicate, CAST(:value AS jsonb), :method, :version_id, :quote, "
                      "CAST(:event_date AS date), CAST(:source_date AS date))"),
                 {"event_date": None, "source_date": None, **claim, "value": json.dumps(claim["value"], ensure_ascii=False)})
    return True


def sync_trials(version_ids: list[str], engine=None, fetch=fetch_versions, ask=ask_country) -> dict:
    from db.session import get_engine

    engine = engine or get_engine()
    items, missing = fetch(list(dict.fromkeys(version_ids)))
    plans, skipped = [], []
    for item in items:
        plan = trial_plan(item)
        if plan:
            plans.append(plan)
        else:
            skipped.append(item.get("version_id"))

    # 国家：缓存里没有的名，每个名只问一次，最多 4 个并发
    names = sorted({p["org"]["id_value"] for p in plans if p["org"]})
    cached = {}
    if names:
        with engine.begin() as conn:
            cached = {r.name_norm: dict(r._mapping) for r in conn.execute(text(
                "SELECT name_norm, country, reason, model FROM atlas_org_country_cache WHERE name_norm = ANY(:n)"),
                {"n": names})}
    todo = {}
    for p in plans:
        if p["org"] and p["org"]["id_value"] not in cached and p["org"]["id_value"] not in todo:
            todo[p["org"]["id_value"]] = (p["org"]["name"], p["countries"])
    with ThreadPoolExecutor(LLM_WORKERS) as pool:
        answers = dict(zip(todo, pool.map(lambda v: ask(*v), todo.values())))
    if todo:
        logger.info(f"[objects] 模型判定申办方国家 {len(todo)} 个")

    results = []
    with engine.begin() as conn:
        for norm, a in answers.items():
            conn.execute(text("INSERT INTO atlas_org_country_cache (name_norm, country, reason, model) "
                              "VALUES (:n, :country, :reason, :model) ON CONFLICT (name_norm) DO NOTHING"),
                         {"n": norm, **a})
            cached[norm] = {"name_norm": norm, **a}
        for p in plans:
            for obj in [p["trial"], p["org"], *p["drugs"], *p["extra"]]:
                if obj:
                    _upsert_object(conn, obj)
            claims = list(p["claims"])
            if p["org"]:
                c = cached[p["org"]["id_value"]]
                claims.append({"subject_id": p["org"]["object_id"], "predicate": "org.country", "method": "model",
                               "value": {"country": c["country"], "reason": c["reason"], "model": c["model"]},
                               "version_id": p["version_id"], "quote": p["org"]["name"]})
            added = sum(append_claim(conn, c) for c in claims)
            results.append({"version_id": p["version_id"], "nct": p["nct"], "trial_id": p["trial"]["object_id"],
                            "claims_added": added})
    return {"items": results, "missing": missing, "skipped": skipped, "countries_asked": len(todo)}


def sync_ncts(ncts: list[str], engine=None, current=fetch_current_versions, fetch=fetch_versions,
              ask=ask_country) -> dict:
    """按登记号同步（M41-R7）：每个登记号从 fabric 取它的现行版本，走原有的 sync_trials 建对象、追加说法。
    申办方国家：sync_trials 先查 atlas_org_country_cache，缓存里有的名不再问模型。fabric 里没有的登记号记在 not_in_fabric。"""
    ncts = list(dict.fromkeys(n.strip().upper() for n in ncts))
    versions = current(ncts)
    out = {"items": [], "missing": [], "skipped": [], "countries_asked": 0}
    if versions:
        out = sync_trials(list(versions.values()), engine=engine, fetch=fetch, ask=ask)
    return {"requested": len(ncts), "synced": len(out["items"]), "claims_added": sum(i["claims_added"] for i in out["items"]),
            "countries_asked": out["countries_asked"], "not_in_fabric": [n for n in ncts if n not in versions],
            "missing": out["missing"], "skipped": out["skipped"]}


# ── 读 ────────────────────────────────────────────────────────────────
def _claims(conn, subject_ids: list[str], limit: int = 1000) -> list[dict]:
    rows = conn.execute(text(
        "SELECT claim_id, subject_id, predicate, value, method, version_id, quote, event_date, source_date, created_at "
        "FROM atlas_claims WHERE subject_id = ANY(:s) ORDER BY created_at, claim_id LIMIT :l"),
        {"s": subject_ids, "l": limit})
    return [{**dict(r._mapping), "created_at": r.created_at.isoformat(),
             "event_date": r.event_date.isoformat() if r.event_date else None,
             "source_date": r.source_date.isoformat() if r.source_date else None} for r in rows]


def _current(claims: list[dict], predicate: str):
    hits = [c for c in claims if c["predicate"] == predicate]
    return hits[-1] if hits else None


def _org_brief(conn, org_id: str) -> dict | None:
    row = conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id=:o AND kind='org'"),
                       {"o": org_id}).first()
    if not row:
        return None
    country = _current(_claims(conn, [org_id], 200), "org.country")
    return {"object_id": row.object_id, "name": row.name,
            "country": country["value"]["country"] if country else None,
            "country_method": country["method"] if country else None}


def get_trial(nct: str, engine=None) -> dict | None:
    from db.session import get_engine

    nct = nct.strip().upper()
    oid = object_id("trial", "nct", nct)
    with (engine or get_engine()).begin() as conn:
        if not conn.execute(text("SELECT 1 FROM atlas_objects WHERE object_id=:o"), {"o": oid}).first():
            return None
        claims = _claims(conn, [oid])
        phase, status = _current(claims, "trial.phase"), _current(claims, "trial.status")
        sponsor, studies = _current(claims, "trial.sponsor"), _current(claims, "trial.studies")
        brief = _org_brief(conn, sponsor["value"]["object_id"]) if sponsor else None
        if brief:  # M7-R7：申办方表里的复核标记；表里没有这个申办方就是 None
            row = conn.execute(text("SELECT s.needs_review FROM atlas_objects o JOIN atlas_sponsors s "
                                    "ON s.name_norm = o.id_value WHERE o.object_id = :o"),
                               {"o": brief["object_id"]}).first()
            brief["needs_review"] = row.needs_review if row else None
        test_drugs, conditions = _current(claims, "trial.test_drugs"), _current(claims, "trial.conditions")
        first_posted = _current(claims, "trial.first_posted")  # M10-R8
        return {"nct": nct, "object_id": oid,
                "phase": phase["value"] if phase else None, "status": status["value"] if status else None,
                "sponsor": brief,
                "drugs": studies["value"] if studies else [],
                "test_drugs": test_drugs["value"]["drugs"] if test_drugs else [],
                "conditions": conditions["value"] if conditions else [],
                "first_posted": first_posted["value"] if first_posted else None, "claims": claims}


def org_timeline(org_id: str, engine=None) -> dict | None:
    from db.session import get_engine

    with (engine or get_engine()).begin() as conn:
        org = _org_brief(conn, org_id)
        if not org:
            return None
        trials = [r.subject_id for r in conn.execute(text(
            "SELECT DISTINCT subject_id FROM atlas_claims WHERE predicate='trial.sponsor' "
            "AND value->>'object_id' = :o LIMIT 500"), {"o": org_id})]
        return {**org, "trials": sorted(trials), "timeline": _claims(conn, [org_id, *trials], 2000)}


# ── 清库（M40-R6）──────────────────────────────────────────────────────
RESET_TABLES = ("atlas_objects", "atlas_claims")  # 国家缓存 atlas_org_country_cache 和旧表不动


def reset(dry_run: bool, engine=None) -> dict:
    """删光 atlas_objects 和 atlas_claims 的行，返回 {"dry_run", "deleted": {表名: 行数}}；dry_run 只数不删。
    说法表有"只追加"的行触发器（V019），逐行 DELETE 会被它拒绝，所以用 TRUNCATE（语句级，不触发行触发器；
    说法表指向对象表，两张一起清）。不关触发器；序号（claim_id）从头排。数和清在同一个事务里，清之前先锁住两张表。"""
    from db.session import get_engine

    with (engine or get_engine()).begin() as conn:
        if not dry_run:
            conn.execute(text("SET LOCAL lock_timeout = '30s'"))
            conn.execute(text("LOCK TABLE atlas_claims, atlas_objects IN ACCESS EXCLUSIVE MODE"))
        deleted = {t: conn.execute(text(f"SELECT count(*) FROM {t}")).scalar() for t in RESET_TABLES}
        if not dry_run:
            conn.execute(text("TRUNCATE TABLE atlas_claims, atlas_objects RESTART IDENTITY"))
    return {"dry_run": dry_run, "deleted": deleted}


def main(argv=None) -> int:
    """python -m core_engine.objects reset --dry-run | --confirm（经 scripts/atlas.sh run）。
    不带 --confirm 也不带 --dry-run：拒绝，退出码 2；两个都带：只数不删。最后一行是 JSON。"""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m core_engine.objects")
    sub = parser.add_subparsers(dest="command", required=True)
    cmd = sub.add_parser("reset", help="删光对象和说法（保留国家缓存）")
    cmd.add_argument("--confirm", action="store_true", help="真删")
    cmd.add_argument("--dry-run", action="store_true", help="只数不删")
    sync = sub.add_parser("sync-ncts", help="按登记号从 fabric 取现行版本，同步进对象和说法（M41-R7）")
    sync.add_argument("ncts", nargs="+", metavar="NCT", help="登记号，如 NCT06387069")
    args = parser.parse_args(argv)
    if args.command == "sync-ncts":
        bad = [n for n in args.ncts if not re.fullmatch(r"NCT\d{8}", n.strip().upper())]
        if bad:
            print(json.dumps({"error": "invalid_nct", "ncts": bad}))
            return 2
        result = sync_ncts(args.ncts)
        print(json.dumps(result))
        return 1 if result["not_in_fabric"] or result["missing"] else 0
    if not (args.confirm or args.dry_run):
        print(json.dumps({"error": "refused: give --dry-run or --confirm"}))
        return 2
    print(json.dumps(reset(dry_run=args.dry_run)))
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
