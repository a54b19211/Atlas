"""中文通用名对药（M61）：只认官方给出的"中文名—英文名"对子，把受理号、四张监管名单里的中文药名对到药对象。

三个来源（fabric 现行版本，字段在 facts.extra 下）：
  cde_ctr    登记平台：trial_drugs[] 每个药的 name_cn / name_en（曾用名只在 clean_text 里，当英文一侧的别名）
  cde_hymlj  化学药品目录集：name_cn / name_en / approval_no / approved_on
  cde_xxgk   受理信息：药品名称里写成"中文通用名(研发代号)"的，取 atlas 里已有的 app.drug_name 说法（不再翻 fabric 的 15 万条）
模型、维基不进对子表。

对上以后写（都是 method=registry，只加不改，同值不追加）：
  drug.name_cn    药对象上：{name, salt, official_name, forms, en, pair{source, record}}
  app.drug_cn     受理号对象上：{object_id, name, cn_main, via: cn_generic|en_generic, pair}；和 M45 的 app.drug 不一致另写 app.drug_diff
  reg.drug        四张名单（沿用 M20 的值，via 里多一个 cn_generic，agree 按所有非空的路算）；不一致写 reg.drug_diff
  drug.possibly_same  一个中文名对出两个不同的药：两边各一条，status=待人核（M60 的 same_drug 清单直接列）
对子、状态、出处存在 atlas_cn_pairs（V063，可整张重建）。

  python -m core_engine.cn_generic run [--apply] [--no-fabric]   默认只读预演（不写库），--apply 才写；--no-fabric 只用 atlas 里已有的对子表
  python -m core_engine.cn_generic report                         四张名单、受理号对到药的比例，没对上的按原因分类
  python -m core_engine.cn_generic sample --n 100 [--seed 1]      随机抽 n 条"中文通用名"这条路对上的，给人看
最后一行都是 JSON，带 db。英文名落药对象用 M52 的 resolve_one，不另写一套。
"""
import argparse
import json
import random
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path

from loguru import logger
from sqlalchemy import text

from core_engine import objects
from core_engine.regulatory import combine_routes

WORDS_FILE = Path(__file__).resolve().parents[1] / "ontology" / "cn_drug_words.json"
CJK = re.compile(r"[一-鿿]")
LATIN = re.compile(r"[A-Za-z]")
PAREN = re.compile(r"[（(\[【][^）)\]】]*[）)\]】]")
STRENGTH = re.compile(r"\d+(?:\.\d+)?\s*(?:mg|g|ml|μg|ug|iu|u|万单位|单位|%|mci|mmol)(?:/\d*(?:\.\d+)?\s*(?:ml|g|mg|瓶|支|片|粒))?", re.I)
BRACKET_CODE = re.compile(r"^(?P<cn>[^()（）]*[一-鿿][^()（）]*)\s*[(（](?P<code>[A-Za-z][A-Za-z0-9\-]{2,14})[)）]\s*(?P<tail>[^()（）]*)$")
EN_FORM_TOK = set("tablets tablet capsules capsule injection lnjection for oral solution suspension enteric coated soft dispersible extended "
                  "release sustained controlled film concentrated granules dry powder eye drops cream ointment gel spray patch liposome "
                  "liposomal emulsion lyophilized orally disintegrating chewable effervescent modified delayed implant microspheres "
                  "sublingual gastro resistant prolonged injectable infusion tables tabets tabs injecion enteric-coated cataplasms cataplasm patches vaginal suppository suppositories depot kit prefilled pre-filled pen cartridge".split())
EN_SALT_TOK = set("sodium potassium calcium magnesium hydrochloride hcl mesylate maleate fumarate succinate phosphate sulfate sulphate citrate "
                  "tartrate besylate acetate bromide tosylate lactate hydrobromide disodium dipotassium dihydrochloride dihydrate trihydrate monohydrate "
                  "hemihydrate sesquihydrate hydrate anhydrous tosilate besilate hydrohloride".split())
EN_INORG_TOK = set("chloride bicarbonate carbonate nitrate iodide fluoride oxide hydroxide gluconate lactate".split())
STATUS_OK = ("matched", "new")


def load_words(path: Path = WORDS_FILE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ── 中文名清洗（R2）：纯函数 ──────────────────────────────────────────
def _split_salt(full: str, cfg: dict) -> tuple[str, str | None]:
    if full in cfg["inorganic_exceptions"]:
        return full, None
    main, parts = full, []
    for w in sorted(cfg["hydrate_words"] + cfg["base_words"], key=len, reverse=True):
        if main.endswith(w) and len(main) - len(w) >= 3:
            main, parts = main[:-len(w)], [w] + parts
            break
    for w in sorted(cfg["acid_words"], key=len, reverse=True):
        if main.startswith(w) and len(main) - len(w) >= 3:
            main, parts = main[len(w):], [w] + parts
            break
    return main, ("".join(parts) or None)


def cn_clean(name: str, cfg: dict) -> dict:
    """{full: 去剂型后（盐保留）, main: 再去盐, salt, forms, strength, paren, flags}。
    flags：not_drug（透析液之类）、combo（复方、多成分）、has_code（名字里夹研发代号）。去不动或名字太短就不去。"""
    s = unicodedata.normalize("NFKC", name or "").strip()
    for a, b in cfg.get("char_variants", {}).items():
        s = s.replace(a, b)
    paren = PAREN.findall(s)
    s = PAREN.sub("", s)
    strength = [m.group(0) for m in STRENGTH.finditer(s)]
    s = STRENGTH.sub("", s).strip(" ,，、/-")
    s = re.sub(r"\s+", "", s) if CJK.search(s) and not LATIN.search(s) else re.sub(r"\s+", " ", s).strip()
    flags, forms = [], []
    if any(s.endswith(w) for w in cfg["not_drug_words"]):
        flags.append("not_drug")
    for w in sorted(cfg["form_head_words"], key=len, reverse=True):
        if s.startswith(w) and len(s) - len(w) >= 2:
            s, forms = s[len(w):], forms + [w + "(头)"]
            break
    tails = sorted(cfg["form_words"], key=len, reverse=True)
    while True:
        for w in tails:
            if s.endswith(w) and len(s) - len(w) >= 2:
                s, forms = s[:-len(w)], forms + [w]
                break
        else:
            break
    full = s
    if any(m in full for m in cfg["combo_markers"]):
        flags.append("combo")
    if objects.find_dev_codes(full):
        flags.append("has_code")
    main, salt = _split_salt(full, cfg)
    return {"full": full, "main": main, "salt": salt, "forms": forms, "strength": strength, "paren": paren, "flags": flags}


# ── 英文名清洗：只取匹配键，落药对象交给 M52 ─────────────────────────────
def en_info(en: str) -> dict:
    s = unicodedata.normalize("NFKC", en or "")
    raw = s
    s = re.sub(r"[(\[][^)\]]*[)\]]", " ", s).lower()
    tokens = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", s)
    if tokens:  # 官方写法里剂型词和药名粘在一起：ertugliflozintablets
        tokens[-1] = re.sub(r"(tablets?|tabletse|capsules?|injection)$", "", tokens[-1]) if len(tokens[-1]) > 9 else tokens[-1]
        tokens = [t for t in tokens if t]
    while len(tokens) > 1 and tokens[-1] in EN_FORM_TOK:
        tokens.pop()
    has_salt = False
    while len(tokens) > 1 and tokens[-1] in EN_SALT_TOK:
        tokens.pop()
        has_salt = True
    if len(tokens) > 1 and tokens[0] in EN_SALT_TOK and tokens[1] not in EN_INORG_TOK:
        tokens.pop(0)
        has_salt = True
    combo = any(t in ("and", "with", "plus") for t in tokens) or "/" in raw or "+" in raw
    return {"key": objects.normalize_name(" ".join(tokens)), "has_salt": has_salt, "combo": combo}


def _edit_distance(a: str, b: str, cap: int = 3) -> int:
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


# ── 取对子（R1）：纯函数，不连库 ───────────────────────────────────────
def _extra_of(item: dict) -> dict:
    return item.get("extra") or (item.get("facts") or {}).get("extra") or item.get("facts") or {}


def pairs_from_item(item: dict) -> list[dict]:
    """一条 fabric 版本 → 中英文对子（登记平台、目录集）。不检查对错，只取原样；坏的在 prepare 里按原因跳过。"""
    sid, extra = item.get("source_id"), _extra_of(item)
    base = {"source": sid, "record": str(item.get("source_record_id") or ""), "version_id": item.get("version_id")}
    out = []
    if sid == "cde_ctr":
        alias = re.search(r"曾用名: *([^\n]*)", item.get("clean_text") or "")
        for d in extra.get("trial_drugs") or []:
            cn, en = (d.get("name_cn") or "").strip(), (d.get("name_en") or "").strip()
            if cn and en:
                out.append({**base, "cn": cn, "en": en, "en_alias": (alias.group(1).strip() if alias else None) or None,
                            "quote": f"药物名称（中文）：{cn}\n药物名称（英文）：{en}"})
    elif sid == "cde_hymlj":
        cn, en = (extra.get("name_cn") or "").strip(), (extra.get("name_en") or "").strip()
        if cn and en:
            out.append({**base, "cn": cn, "en": en, "approval_no": extra.get("approval_no"), "source_date": extra.get("approved_on"),
                        "quote": f"药品名称：{cn}\n药品名称（英文）：{en}"})
    return out


def bracket_pairs(names: dict[str, dict]) -> list[dict]:
    """受理信息里写成"中文通用名(研发代号)"的名字 → 对子（英文一侧是研发代号）。names：药名 → {version_id, record}。"""
    out = []
    for name, ref in names.items():
        m = BRACKET_CODE.match(unicodedata.normalize("NFKC", name))
        if not m or m["tail"].strip() and not re.fullmatch(r"[一-鿿]{0,8}", m["tail"].strip()):
            continue
        codes = objects.find_dev_codes(m["code"])
        if len(codes) == 1 and len(CJK.findall(m["cn"])) >= 2:
            out.append({"source": "cde_xxgk", "record": ref.get("record") or "", "version_id": ref.get("version_id"), "cn": m["cn"].strip() + m["tail"].strip(),
                        "en": m["code"], "code": codes[0][0], "quote": name})
    return out


def prepare(pair: dict, cfg: dict) -> dict:
    """给一个对子补上清洗结果和不能用的原因（skip）。"""
    cn, en = cn_clean(pair["cn"], cfg), en_info(pair["en"])
    p = {**pair, "cn_info": cn, "en_info": en, "skip": None}
    raw_en = (pair["en"] or "").strip()
    if not CJK.search(pair["cn"]) or CJK.search(raw_en) or not LATIN.search(raw_en) or raw_en.upper() in ("NA", "N/A"):
        p["skip"] = "bad_pair"
    elif "has_code" in cn["flags"] and "code" not in pair:
        p["skip"] = "skipped_code_name"
    elif "not_drug" in cn["flags"]:
        p["skip"] = "skipped_not_drug"
    elif "combo" in cn["flags"] or en["combo"]:
        p["skip"] = "skipped_combo"
    elif len(en["key"]) < cfg.get("pair_min_en_len", 3):
        p["skip"] = "bad_pair"
    return p


def group_pairs(prepared: list[dict]) -> dict[str, dict]:
    """按中文主名分组。盐：同一个中文全名下只要有一条英文也带盐（或没有盐可拆），才用去盐的主名；否则保留全名。"""
    by_full = defaultdict(list)
    for p in prepared:
        if not p["skip"]:
            by_full[p["cn_info"]["full"]].append(p)
    groups: dict[str, dict] = {}
    for full, ps in by_full.items():
        info = ps[0]["cn_info"]
        confirmed = bool(info["salt"]) and any(x["en_info"]["has_salt"] for x in ps)
        main = info["main"] if confirmed else full
        g = groups.setdefault(main, {"main": main, "pairs": [], "salt": None, "salt_confirmed": False})
        g["pairs"].extend(ps)
        if confirmed:
            g["salt"], g["salt_confirmed"] = info["salt"], True
    return groups


def merge_variants(group: dict) -> dict[str, str]:
    """组内英文键：编辑距离 ≤2、长度 ≥6 的拼写变体并到支持条数更多的那个（官方自己的拼写错误，如 atorvastain）。返回 键 → 代表键。"""
    support = Counter(p["en_info"]["key"] for p in group["pairs"])
    rep = {k: k for k in support}
    for k in sorted(support, key=lambda x: (-support[x], x)):
        for other in sorted(support, key=lambda x: (-support[x], x)):
            if other == k or rep[other] != other or support[other] <= support[k] or min(len(k), len(other)) < 6:
                continue
            if _edit_distance(k, other) <= 2:
                rep[k] = other
                break
    return rep


# ── 落到药对象（R3、R5）──────────────────────────────────────────────
def anchor_id(identity: dict) -> str:
    a = identity["anchor"]
    t = a.get("type")
    if t == "skeleton":
        return "skeleton:" + a["node_ids"][0]
    if t == "chembl":
        return "chembl:" + a["chembl_id"]
    if t == "ncit":
        return "ncit:" + a["code"]
    if t == "object":
        return "object:" + a["object_id"]
    return t


class M52Resolver:
    """英文名 → 锚点：用 M52 的 resolve_one（强编号、别名精确、去剂型和盐再查）。结果按英文键缓存。"""

    def __init__(self, idx, m52cfg, words):
        self.idx, self.cfg, self.words, self.cache = idx, m52cfg, words, {}

    def __call__(self, key: str, raw: str = "") -> dict:
        if key not in self.cache:
            from disambiguation.drug_flow import resolve_one

            obj = {"object_id": objects.object_id("drug", "name", key), "name": raw or key, "id_scheme": "name", "id_value": key}
            out = resolve_one(obj, {"aliases": [], "tumor": None, "text": raw or key}, self.idx, self.cfg, self.words)
            ident = out["identity"]
            self.cache[key] = {"status": ident["status"], "anchor_id": anchor_id(ident), "identity": ident, "result": out}
        return self.cache[key]


def typo_budget(key: str) -> int:
    """允许差几个字符算"疑似拼错"：不到 6 个字符不判；6–9 个差 1；10–12 个差 2；13 个以上差 3。差 2 个以上的还要整体相似度不低于 0.85。"""
    return 0 if len(key) < 6 else (1 if len(key) < 10 else (2 if len(key) < 13 else 3))


def nearest_known(key: str, known: dict[int, list[str]]) -> tuple[str, int] | None:
    """known：长度 → 已知名字（骨架、NCI、ChEMBL、我们自己的药别名，规范化后）。找编辑距离在预算内、又不完全相同的最近一个。"""
    budget = typo_budget(key)
    if not budget or re.search(r"\d", key) or len(key.split()) > 3:  # 带数字的是研发代号，差一位就是另一个药，不判
        return None
    best = None
    for n in range(len(key) - budget, len(key) + budget + 1):
        for name in known.get(n, ()):
            if name == key or (name[0] != key[0] and name[-1] != key[-1]):
                continue
            d = _edit_distance(key, name, budget)
            if d <= budget and (d <= 1 or SequenceMatcher(None, key, name).ratio() >= 0.85) and (best is None or d < best[1]):
                best = (name, d)
    return best


def known_names(idx) -> dict[int, list[str]]:
    """M52 的查找表里所有名字，按长度分桶（骨架别名、NCI 名字、ChEMBL 名字、药别名表）。"""
    out: dict[int, set[str]] = defaultdict(set)
    for table in (idx.skel_names, idx.ncit_names, idx.chembl_names, idx.own):
        for name in table:
            if isinstance(name, str) and len(name) >= 6:
                out[len(name)].add(name)
    return {k: sorted(v) for k, v in out.items()}


def key_support(prepared: list[dict]) -> Counter:
    """每个英文键在几条不同的原件记录里出现（来源＋记录号去重）。"""
    seen = {(p["en_info"]["key"], p["source"], p["record"]) for p in prepared if not p["skip"]}
    return Counter(k for k, _, _ in seen)


def resolve_groups(groups: dict[str, dict], resolver, existing: dict, known: dict | None = None, support: Counter | None = None) -> dict:
    """给每个组定状态和药对象。existing：{objects: 已有药对象号集合, by_anchor: 锚点 → 药对象号}。返回 {main: group}（补上 status、object_id 等）。
    known、support 都给了才判"疑似官方拼错"（pending_typo）：没对上任何药、只在一条原件里出现、和已知名字只差一两个字符。"""
    for main, g in groups.items():
        rep = merge_variants(g)
        keys = Counter(rep[p["en_info"]["key"]] for p in g["pairs"])
        raw_of = {}
        for p in g["pairs"]:
            raw_of.setdefault(rep[p["en_info"]["key"]], p["en"])
        res = {k: resolver(k, raw_of[k]) for k in keys}
        g["keys"], g["variant_of"] = dict(keys), {k: v for k, v in rep.items() if k != v}
        if any(r["status"] == "human" for r in res.values()):
            g["status"], g["reason"] = "pending_ambiguous_en", "一个英文名在 M52 里对出不止一个药"
            continue
        anchors = {r["anchor_id"] if r["status"] != "new" else "new:" + k for k, r in res.items()}
        if len(anchors) > 1:
            g["status"], g["reason"] = "pending_multi", "一个中文名对出两个不同的英文名（落在不同的药）：" + "；".join(sorted(keys))
            g["anchors"] = sorted(anchors)
            g["objects"] = {k: objects.object_id("drug", "name", k) for k in keys}
            continue
        best = sorted(keys, key=lambda k: (-keys[k], len(k), k))[0]
        r = res[best]
        oid = objects.object_id("drug", "name", best)
        anchor = r["anchor_id"]
        if r["status"] == "matched" and anchor.startswith("object:"):
            oid = anchor.split(":", 1)[1]
        elif oid in existing["objects"]:
            pass
        elif r["status"] == "matched" and anchor in existing["by_anchor"]:
            oid = existing["by_anchor"][anchor]
        if r["status"] != "matched" and oid not in existing["objects"] and known is not None and (support or {}).get(best, 0) <= 1:
            near = nearest_known(best, known)  # 官方原件里拼错的英文名：不建药对象，进待人核
            if near:
                g.update(status="pending_typo", object_id=None, anchor="typo_of:" + near[0], en_key=best, reason=f"疑似官方拼错：只在一处出现，和已知名字 {near[0]} 只差 {near[1]} 个字符")
                continue
        if existing.get("ok") is not None:
            target = ok_target(r, anchor, objects.object_id("drug", "name", best), existing)
            if target is None:  # 目标不是认上的药：只出候选，不写中文名、不连受理号和名单、不新建认药（M68，产品 12-02）
                st = existing["state"].get(oid) or "还没有认药结果"
                g.update(status="candidate", object_id=None, candidate_object=oid, anchor=anchor, en_key=best, identity=r["identity"], resolve=r["result"],
                         reason=f"对上的药还不是认上的药（认药状态：{st}），只出候选")
                continue
            oid = target
        g.update(status="matched" if r["status"] == "matched" else "new", object_id=oid, anchor=anchor, en_key=best,
                 identity=r["identity"], resolve=r["result"], reason="")
    return groups


def ok_target(r: dict, anchor: str, name_oid: str, existing: dict) -> str | None:
    """英文名对到的药对象里，哪个是"认上的药"（最新 drug.identity 是 matched）：锚点上已有的认上的药优先，其次英文名自己的药对象（要认上了才算）。没有就是 None。"""
    ok = existing["ok"]
    if r["status"] == "matched":
        if anchor.startswith("object:"):
            t = anchor.split(":", 1)[1]
            return t if t in ok else None
        t = existing["by_anchor"].get(anchor)
        if t and t in ok:
            return t
    return name_oid if name_oid in ok else None


def cn_index(groups: dict[str, dict]) -> dict[str, dict]:
    """中文主名 → {object_id, pair}（只含对上了的组）。"""
    out = {}
    for main, g in groups.items():
        if g.get("status") in STATUS_OK:
            p = g["pairs"][0]
            out[main] = {"object_id": g["object_id"], "cn_main": main, "pair": {"source": p["source"], "record": p["record"], "en": p["en"]}}
    return out


class Lookup:
    """药名 → {药对象号: 药名}。先按中文主名查（先去盐的、再带盐的），查不到且名字是纯英文通用名时走 M52（补充条，只认对上的，不新建）。"""

    def __init__(self, index: dict[str, dict], cfg: dict, en_resolver=None, existing: dict | None = None):
        self.index, self.cfg, self.en_resolver, self.existing = index, cfg, en_resolver, existing or {"objects": set(), "by_anchor": {}}
        self.new_en: dict[str, str] = {}   # 补充条里要新建的药对象：对象号 → 英文键

    def find(self, name: str) -> dict | None:
        info = cn_clean(name, self.cfg)
        if info["flags"] or not info["full"]:
            return None
        if CJK.search(info["full"]):
            for k in (info["main"], info["full"]):
                if k in self.index:
                    e = self.index[k]
                    return {"object_id": e["object_id"], "via": "cn_generic", "cn_main": e["cn_main"], "pair": e["pair"]}
            return None
        if self.en_resolver and re.fullmatch(r"[A-Za-z][A-Za-z \-']{3,}", info["full"]):
            ei = en_info(info["full"])
            if ei["combo"] or not ei["key"]:
                return None
            r = self.en_resolver(ei["key"], info["full"])
            if r["status"] != "matched":
                return None
            if self.existing.get("ok") is not None:
                oid = ok_target(r, r["anchor_id"], objects.object_id("drug", "name", ei["key"]), self.existing)
                if oid is None:
                    return None
            else:
                oid = r["anchor_id"].split(":", 1)[1] if r["anchor_id"].startswith("object:") else \
                    self.existing["by_anchor"].get(r["anchor_id"]) or objects.object_id("drug", "name", ei["key"])
                if oid not in self.existing["objects"]:
                    self.new_en[oid] = ei["key"]
            return {"object_id": oid, "via": "en_generic", "cn_main": ei["key"], "pair": {"source": "m52", "record": "", "en": info["full"]}}
        return None

    def __call__(self, name: str) -> dict[str, str]:
        hit = self.find(name)
        return {hit["object_id"]: name} if hit else {}


# ── 读库 ──────────────────────────────────────────────────────────────
def read_existing(conn) -> dict:
    objs = {r[0] for r in conn.execute(text("SELECT object_id FROM atlas_objects WHERE kind='drug'"))}
    by_anchor, ok, state = {}, set(), {}
    for r in conn.execute(text("SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE predicate='drug.identity' ORDER BY subject_id, claim_id DESC")):
        v = r.value or {}
        state[r.subject_id] = v.get("status")
        if v.get("status") == "matched":
            ok.add(r.subject_id)  # 认上的药：最新一条认药说法是"对上了"（含 AI 抽检通过待老师复看的，含规则并的）
        if v.get("status") == "matched" and v.get("anchor"):
            try:
                a = anchor_id(v)
            except KeyError:
                continue
            if not a.startswith("object:"):
                by_anchor.setdefault(a, r.subject_id)
                if r.subject_id < by_anchor[a]:
                    by_anchor[a] = r.subject_id
    return {"objects": objs, "by_anchor": by_anchor, "ok": ok, "state": state}


def read_latest(conn, predicate: str, scalar: bool = True) -> dict[str, str]:
    rows = conn.execute(text("SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE predicate=:p ORDER BY subject_id, claim_id DESC"), {"p": predicate})
    return {r.subject_id: (r.value if not scalar else (r.value if isinstance(r.value, str) else json.dumps(r.value, ensure_ascii=False))) for r in rows}


def read_xxgk_names(conn, app_names: dict[str, str] | None = None) -> dict[str, dict]:
    """atlas 里受理号的药名（app.drug_name）：药名 → 第一条的版本号和受理号。"""
    out = {}
    for r in conn.execute(text("SELECT DISTINCT ON (subject_id) subject_id, value, version_id FROM atlas_claims WHERE predicate='app.drug_name' ORDER BY subject_id, claim_id DESC")):
        name = r.value if isinstance(r.value, str) else ""
        if name and name not in out:
            out[name] = {"version_id": r.version_id, "record": r.subject_id.rsplit(":", 1)[-1]}
    return out


def read_fabric_pairs(records=None) -> list[dict]:
    """登记平台、目录集：走 fabric 本机读接口（census.iter_fabric_records），不直连 fabric 库。"""
    from core_engine.census import iter_fabric_records

    records = records or iter_fabric_records
    cutoff, out = datetime.now(timezone.utc).isoformat(), []
    for source in ("cde_ctr", "cde_hymlj"):
        for item in records(cutoff, source_id=source):
            out.extend(pairs_from_item({**item, "source_id": item.get("source_id") or source}))
    return out


# ── 写库 ──────────────────────────────────────────────────────────────
MULTI = {"drug.name_cn", "app.drug_cn", "reg.drug", "drug.possibly_same"}


def append_multi(conn, claim: dict) -> bool:
    """一个对象上可以有几条不同值的说法；同值不再追加。"""
    if conn.execute(text("SELECT 1 FROM atlas_claims WHERE subject_id=:s AND predicate=:p AND value=CAST(:v AS jsonb) LIMIT 1"),
                    {"s": claim["subject_id"], "p": claim["predicate"], "v": json.dumps(claim["value"], ensure_ascii=False)}).first():
        return False
    return objects.append_claim(conn, {"version_id": None, **claim})


def ensure_drug(conn, oid: str, key: str, name: str) -> bool:
    exists = conn.execute(text("SELECT 1 FROM atlas_objects WHERE object_id=:o"), {"o": oid}).first()
    if not exists:
        objects._upsert_object(conn, {"object_id": oid, "kind": "drug", "id_scheme": "name", "id_value": key, "name": name})
    return not exists


def write_pairs_table(conn, groups: dict, prepared: list[dict]) -> int:
    rows, seen = [], set()
    where = {id(p): g for g in groups.values() for p in g["pairs"]}
    for p in prepared:
        g = where.get(id(p))
        status = p["skip"] if p["skip"] else (g or {}).get("status", "unresolved")
        k = (p["cn"], p["en"], p["source"], p["record"])
        if k in seen:
            continue
        seen.add(k)
        rows.append({"cn_full": p["cn"], "cn_main": (g or {}).get("main") or p["cn_info"]["main"], "salt": p["cn_info"]["salt"], "forms": json.dumps(p["cn_info"]["forms"], ensure_ascii=False),
                     "en_raw": p["en"], "en_key": p["en_info"]["key"], "en_alias": json.dumps([p["en_alias"]] if p.get("en_alias") else [], ensure_ascii=False),
                     "source": p["source"], "rec": p["record"], "ver": p.get("version_id"), "quote": (p.get("quote") or "")[:500], "status": status,
                     "obj": (g or {}).get("object_id"), "anchor": (g or {}).get("anchor"), "reason": (g or {}).get("reason") or p["skip"]})
    if rows:
        conn.execute(text(
            "INSERT INTO atlas_cn_pairs (cn_full, cn_main, salt, forms, en_raw, en_key, en_alias, source, source_record_id, version_id, quote, status, "
            "drug_object_id, anchor, reason) VALUES (:cn_full, :cn_main, :salt, CAST(:forms AS jsonb), :en_raw, :en_key, CAST(:en_alias AS jsonb), :source, :rec, :ver, "
            ":quote, :status, :obj, :anchor, :reason) ON CONFLICT (cn_full, en_raw, source, source_record_id) DO UPDATE SET cn_main=EXCLUDED.cn_main, "
            "salt=EXCLUDED.salt, forms=EXCLUDED.forms, en_key=EXCLUDED.en_key, en_alias=EXCLUDED.en_alias, version_id=EXCLUDED.version_id, "
            "quote=EXCLUDED.quote, status=EXCLUDED.status, drug_object_id=EXCLUDED.drug_object_id, anchor=EXCLUDED.anchor, reason=EXCLUDED.reason, last_seen=CURRENT_DATE"),
            [dict(r, source=r["source"]) for r in rows])
    return len(rows)


def write_drug_claims(conn, groups: dict) -> dict:
    stat, cache = Counter(), {}
    for main, g in groups.items():
        if g.get("status") in STATUS_OK:
            oid = g["object_id"]
            if ensure_drug(conn, oid, g["en_key"], g["en_key"]):
                stat["new_drug_objects"] += 1
                write_identity_conn(conn, oid, g["resolve"], cache)
            seen = set()
            for p in g["pairs"]:
                k = (p["cn"], p["en"], p["source"])
                if k in seen:
                    continue
                seen.add(k)
                value = {"name": main, "salt": p["cn_info"]["salt"] if g["salt_confirmed"] else None, "official_name": p["cn"],
                         "forms": p["cn_info"]["forms"], "en": p["en"], "pair": {"source": p["source"], "record": p["record"]}}
                if append_multi(conn, {"subject_id": oid, "predicate": "drug.name_cn", "value": value, "method": "registry",
                                       "version_id": p.get("version_id"), "quote": (p.get("quote") or "")[:300], "source_date": (p.get("source_date") or None)}):
                    stat["drug.name_cn"] += 1
        elif g.get("status") == "pending_multi":
            objs = sorted(set(g["objects"].values()))
            objs = [o for o in objs if conn.execute(text("SELECT 1 FROM atlas_objects WHERE object_id=:o"), {"o": o}).first()]  # 不新建药对象
            for a in objs:
                for b in objs:
                    if a < b and append_multi(conn, {"subject_id": a, "predicate": "drug.possibly_same", "method": "registry", "quote": g["main"],
                                                     "value": {"status": "待人核", "other": b, "reason": "同一个中文名对出两个英文名", "cn": g["main"], "keys": sorted(g["keys"])}}):
                        stat["drug.possibly_same"] += 1
                        append_multi(conn, {"subject_id": b, "predicate": "drug.possibly_same", "method": "registry", "quote": g["main"],
                                            "value": {"status": "待人核", "other": a, "reason": "同一个中文名对出两个英文名", "cn": g["main"], "keys": sorted(g["keys"])}})
    return dict(stat)


def write_identity_conn(conn, oid: str, resolved: dict, cache: dict | None = None) -> None:
    """cache：同一批新对象共用一个字典，人工确认过的写法只读一次。同写法有人工确认的，写人工的（review_inherit），程序结果留在 auto。"""
    from core_engine.drug_identity import confirmed_spellings, inherit

    i, method = resolved["identity"], resolved["method"]
    cache = {} if cache is None else cache
    if "conf" not in cache:
        cache["conf"] = confirmed_spellings(conn)
    name = conn.execute(text("SELECT name FROM atlas_objects WHERE object_id=:o"), {"o": oid}).scalar() or ""
    got = inherit(cache["conf"], oid, name, i, method)
    if got:
        i, method = got
    objects.append_claim(conn, {"subject_id": oid, "predicate": "drug.identity", "value": i, "method": method, "version_id": None,
                               "quote": (i.get("matched_name") or i["reason"])[:300]})


# ── 受理号、监管名单 ───────────────────────────────────────────────────
def link_applications(conn, lookup: Lookup, apply: bool) -> dict:
    names = read_latest(conn, "app.drug_name")
    types = read_latest(conn, "app.drug_type")
    old = defaultdict(set)
    for r in conn.execute(text("SELECT subject_id, value->>'object_id' o FROM atlas_claims WHERE predicate='app.drug'")):
        old[r.subject_id].add(r.o)
    stat, memo = Counter(), {}
    for sid, name in names.items():
        stat["applications"] += 1
        hit = memo.get(name, 0)
        if hit == 0:
            hit = memo[name] = lookup.find(name)
        if not hit:
            continue
        stat["linked_" + hit["via"]] += 1
        had = old.get(sid)
        if had:
            stat["both_routes"] += 1
        if had and hit["object_id"] not in had:
            stat["differ"] += 1
        if apply:
            if append_multi(conn, {"subject_id": sid, "predicate": "app.drug_cn", "method": "registry", "quote": name[:300],
                                   "value": {"object_id": hit["object_id"], "name": name, "cn_main": hit["cn_main"], "via": hit["via"], "pair": hit["pair"]}}):
                stat["app.drug_cn"] += 1
            if had and hit["object_id"] not in had:
                if objects.append_claim(conn, {"subject_id": sid, "predicate": "app.drug_diff", "method": "registry", "version_id": None, "quote": name[:300],
                                               "value": {"app_drug": sorted(had), "cn_generic": [hit["object_id"]]}}):
                    stat["app.drug_diff"] += 1
    stat["not_should_match"] = sum(1 for sid in names if types.get(sid, "").strip('"') in ("中药", "中药材", "药用辅料", "体外诊断试剂"))
    return dict(stat)


def link_regulatory(conn, lookup: Lookup, apply: bool) -> dict:
    names = read_latest(conn, "reg.drug_name")
    lists = read_latest(conn, "reg.list")
    routes = defaultdict(lambda: {"dev_code": {}, "application": {}})
    for r in conn.execute(text("SELECT DISTINCT ON (subject_id, value->>'object_id') subject_id, value FROM atlas_claims WHERE predicate='reg.drug' "
                               "ORDER BY subject_id, value->>'object_id', claim_id DESC")):
        for via in r.value.get("via") or []:
            if via in routes[r.subject_id]:
                routes[r.subject_id][via][r.value["object_id"]] = r.value.get("name")
    stat = Counter()
    for sid, name in names.items():
        lst = lists.get(sid, "?").strip('"')
        stat[lst + ":total"] += 1
        route_c = lookup(name.strip('"')) if name else {}
        values, diff = combine_routes({**routes[sid], "cn_generic": route_c})
        if values:
            stat[lst + ":matched"] += 1
        if route_c:
            stat[lst + ":cn_generic"] += 1
        if diff:
            stat[lst + ":differ"] += 1
        if apply and route_c:
            for v in values:
                if append_multi(conn, {"subject_id": sid, "predicate": "reg.drug", "value": v, "method": "registry", "quote": name[:300]}):
                    stat["reg.drug"] += 1
            if diff and objects.append_claim(conn, {"subject_id": sid, "predicate": "reg.drug_diff", "value": diff, "method": "registry", "version_id": None, "quote": name[:300]}):
                stat["reg.drug_diff"] += 1
    return dict(stat)


# ── 跑一遍 ────────────────────────────────────────────────────────────
def run(engine, apply: bool = False, fabric: bool = True, records=None, sample: int | None = None, seed: int = 20261202,
        spot_out: str | None = None, ok_extra: set | None = None) -> dict:
    from core_engine import drug_identity

    cfg, m52cfg, words = load_words(), drug_identity.load_config(), objects.load_drug_words()
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '300s'"))
        idx = drug_identity.load_index(conn)
        existing = read_existing(conn)
        if ok_extra:  # 预演用：假设这些药对象已经认上了（比如抽检过关的小类转自动连以后）
            existing["ok"] |= set(ok_extra)
        xx = read_xxgk_names(conn)
        stored = [dict(r._mapping) for r in conn.execute(text("SELECT cn_full AS cn, en_raw AS en, source, source_record_id AS record, version_id, quote FROM atlas_cn_pairs WHERE source <> 'cde_xxgk'"))] if not fabric else []
    pairs = (read_fabric_pairs(records) if fabric else stored) + bracket_pairs(xx)
    prepared = [prepare(p, cfg) for p in pairs]
    resolver = M52Resolver(idx, m52cfg, words)
    groups = resolve_groups(group_pairs(prepared), resolver, existing, known_names(idx), key_support(prepared))
    # 括号代号对子：英文一侧是研发代号，药对象是 M10 的 dev_code 对象，直接对上，不走 M52
    for g in groups.values():
        codes = {p["code"] for p in g["pairs"] if "code" in p}
        if codes and g.get("status") != "pending_multi" and len(codes) == 1:
            c = next(iter(codes))
            if existing.get("ok") is not None and objects.object_id("drug", "dev_code", c) not in existing["ok"]:
                g.update(status="candidate", object_id=None, candidate_object=objects.object_id("drug", "dev_code", c), anchor="dev_code:" + c, en_key=c,
                         reason="括号里的代号对象还不是认上的药，只出候选")
                continue
            g.update(status="matched", object_id=objects.object_id("drug", "dev_code", c), anchor="dev_code:" + c, en_key=c, reason="",
                     resolve={"identity": {"status": "matched", "anchor": {"type": "object", "object_id": objects.object_id("drug", "dev_code", c)}, "reason": "括号代号", "matched_name": c, "candidates": []}, "method": "registry"})
    sampled = None
    if sample:  # 只写随机抽到的对子：其余组这一遍当候选，不写、不连
        ok_keys = sorted(m for m, g in groups.items() if g.get("status") in STATUS_OK)
        sampled = set(random.Random(seed).sample(ok_keys, min(sample, len(ok_keys))))
        for m in ok_keys:
            if m not in sampled:
                groups[m]["status"], groups[m]["reason"] = "not_sampled", "这一遍只写随机抽到的对子"
    index = cn_index(groups)
    lookup = Lookup(index, cfg, resolver, existing)
    out_spot = spot_table(groups, existing, spot_out, sampled) if spot_out else None
    out = {"pairs_read": len(pairs), "pairs_usable": sum(1 for p in prepared if not p["skip"]), "skipped": dict(Counter(p["skip"] for p in prepared if p["skip"])),
           "cn_main_groups": len(groups), "groups_by_status": dict(Counter(g.get("status", "unresolved") for g in groups.values())),
           "index_size": len(index), "dry_run": not apply, "sample": sample, "seed": seed, "spot_table": out_spot,
           "target_check": {"connect_to_linked_drug": sum(1 for g in groups.values() if g.get("status") in STATUS_OK or g.get("status") == "not_sampled"),
                            "downgraded_to_candidate": sum(1 for g in groups.values() if g.get("status") == "candidate")}}
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '600s'"))
        if apply:
            out["pairs_rows"] = write_pairs_table(conn, groups, prepared)
            out["drug_claims"] = write_drug_claims(conn, groups)
        out["applications"] = link_applications(conn, lookup, apply)
        if apply:
            cache = {}
            for oid, key in lookup.new_en.items():
                if ensure_drug(conn, oid, key, key):
                    out.setdefault("drug_claims", {})["new_drug_objects_en"] = out.get("drug_claims", {}).get("new_drug_objects_en", 0) + 1
                    write_identity_conn(conn, oid, resolver(key)["result"], cache)
        out["regulatory"] = link_regulatory(conn, lookup, apply)
    out["new_en_objects"] = len(lookup.new_en)
    out["typo_suspects"] = [{"cn": g["main"], "key": g["en_key"], "reason": g["reason"]} for g in groups.values() if g.get("status") == "pending_typo"]
    out["pending_examples"] = [{"cn": g["main"], "keys": sorted(g.get("keys", {})), "reason": g.get("reason")} for g in groups.values() if str(g.get("status", "")).startswith("pending")][:10]
    return out


def spot_table(groups: dict, existing: dict, path: str, sampled: set | None = None) -> dict:
    """抽检表：对上了的组（有 --sample 就是抽到的）一行一组：中文名、英文名、目标药对象、目标认药状态、来源和记录号、判断栏留空给人填。"""
    import csv

    rows = []
    for main, g in sorted(groups.items()):
        if g.get("status") not in STATUS_OK and not (sampled and main in sampled):
            continue
        p = g["pairs"][0]
        rows.append({"中文名": main, "英文名": p["en"], "目标药对象": g.get("object_id") or g.get("candidate_object") or "", "目标认药状态": existing["state"].get(g.get("object_id"), "") if existing.get("state") else "",
                     "来源": p["source"], "记录号": p["record"], "组内对子数": len(g["pairs"]), "correct(是/否)": ""})
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["中文名"])
        w.writeheader()
        w.writerows(rows)
    return {"path": path, "rows": len(rows)}


# ── 报数、抽样 ────────────────────────────────────────────────────────
def report(engine) -> dict:
    cfg = load_words()
    out = {}
    with engine.connect() as conn:
        conn.execute(text("SET statement_timeout = '120s'"))
        lists = read_latest(conn, "reg.list")
        matched = {r[0] for r in conn.execute(text("SELECT DISTINCT subject_id FROM atlas_claims WHERE predicate='reg.drug'"))}
        cn_matched = {r[0] for r in conn.execute(text("SELECT DISTINCT subject_id FROM atlas_claims WHERE predicate='reg.drug' AND value->'via' ? 'cn_generic'"))}
        by = defaultdict(lambda: [0, 0, 0])
        for sid, lst in lists.items():
            k = lst.strip('"')
            by[k][0] += 1
            by[k][1] += sid in matched
            by[k][2] += sid in cn_matched
        out["lists"] = {k: {"total": v[0], "matched": v[1], "ratio": round(v[1] / max(v[0], 1), 4), "via_cn_generic": v[2]} for k, v in by.items()}
        tot = sum(v[0] for v in by.values())
        out["lists_total"] = {"total": tot, "matched": sum(v[1] for v in by.values())}
        names, types = read_latest(conn, "app.drug_name"), read_latest(conn, "app.drug_type")
        with_drug = {r[0] for r in conn.execute(text("SELECT DISTINCT subject_id FROM atlas_claims WHERE predicate IN ('app.drug','app.drug_cn')"))}
        pairs = {}
        for r in conn.execute(text("SELECT cn_main, status FROM atlas_cn_pairs")):
            pairs.setdefault(r.cn_main, set()).add(r.status)
        reasons = Counter()
        for sid, name in names.items():
            if sid in with_drug:
                reasons["已对到药"] += 1
                continue
            name = name.strip('"')
            if types.get(sid, "").strip('"') in ("中药", "中药材", "药用辅料", "体外诊断试剂"):
                reasons["本来不该对（中药、辅料、诊断试剂）"] += 1
                continue
            info = cn_clean(name, cfg)
            if "not_drug" in info["flags"]:
                reasons["本来不该对（透析液等治疗液体）"] += 1
            elif "combo" in info["flags"]:
                reasons["复方或多成分（一名多药）"] += 1
            elif not CJK.search(info["full"]):
                reasons["纯英文名或代号（不走中文路）"] += 1
            elif re.search(r"疫苗|细胞|基因|病毒|质粒|血浆|免疫球蛋白|毒素", info["full"]):
                reasons["疫苗、细胞、基因、血制品（没有通用名对子）"] += 1
            else:
                st = pairs.get(info["main"]) or pairs.get(info["full"])
                if st and any(s.startswith("pending") for s in st):
                    reasons["有官方对子但对出多个药或一名多药（待人核）"] += 1
                elif st:
                    reasons["有官方对子但还没写上（该重跑）"] += 1
                else:
                    reasons["没有官方对子（官方三源里没有这个中文名）"] += 1
        out["applications"] = {"total": len(names), "matched": len(with_drug & set(names)), "ratio": round(len(with_drug & set(names)) / max(len(names), 1), 4), "reasons": dict(reasons)}
    return out


def sample(engine, n: int = 100, seed: int = 1) -> dict:
    with engine.connect() as conn:
        rows = [dict(r._mapping) for r in conn.execute(text(
            "SELECT c.subject_id AS drug, c.value->>'official_name' AS cn, c.value->>'en' AS en, c.value->'pair' AS pair, c.quote FROM atlas_claims c WHERE c.predicate='drug.name_cn'"))]
    random.Random(seed).shuffle(rows)
    return {"n": min(n, len(rows)), "of": len(rows), "items": rows[:n]}


def main(argv=None) -> int:
    from db.session import get_engine

    ap = argparse.ArgumentParser(prog="python -m core_engine.cn_generic")
    ap.add_argument("command", choices=["run", "report", "sample"])
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--no-fabric", action="store_true")
    ap.add_argument("--n", type=int, default=100)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--sample", type=int, help="run：只写随机抽到的 N 个对子（组）")
    ap.add_argument("--spot-out", help="run：抽检表输出路径")
    args = ap.parse_args(argv)
    eng = get_engine()
    if args.command == "run":
        out = run(eng, apply=args.apply, fabric=not args.no_fabric, sample=args.sample, seed=args.seed if args.sample else 20261202, spot_out=args.spot_out)
    elif args.command == "report":
        out = report(eng)
    else:
        out = sample(eng, args.n, args.seed)
    out["db"] = eng.url.database
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
