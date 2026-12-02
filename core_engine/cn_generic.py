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
# 只是一个离子（金属、常见阴离子）：去盐后只剩它们，说明药就是这个盐本身（枸橼酸钾、门冬氨酸钾、醋酸钙），不能拆（T1-03）
EN_ION_TOK = set("sodium potassium calcium magnesium zinc lithium ferrous ferric iron aluminium aluminum ammonium bismuth "
                 "citrate aspartate acetate gluconate lactate chloride bicarbonate carbonate phosphate sulfate sulphate glycerophosphate "
                 "hydroxide oxide iodide fluoride nitrate succinate fumarate".split())
STATUS_OK = ("matched", "new")
_NUCLIDE = r"(?:F|Sr|Tc|Lu|Ga|I|In|Y|Ra|Cu|Zr|Ac|Sm|Tl|Xe|C|N|O|Rb|Ho|Re|Pb|At|Th|Cr|P)"
RADIO = re.compile(rf"[\[［(（]\s*\d{{1,3}}\s*m?\s*{_NUCLIDE}\s*[\]］)）]|^\s*\d{{2,3}}m?{_NUCLIDE}[-\s]")  # [18F]、［89Sr］、(99mTc)、177Lu-…


def load_words(path: Path = WORDS_FILE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ── 中文名清洗（R2）：纯函数 ──────────────────────────────────────────
def _split_salt(full: str, cfg: dict) -> tuple[str, str | None]:
    if full in cfg["inorganic_exceptions"]:
        return full, None
    acids = sorted(cfg["acid_words"], key=len, reverse=True)
    main, parts = full, []
    for w in sorted(cfg["hydrate_words"] + cfg["base_words"], key=len, reverse=True):
        if main.endswith(w) and len(main) - len(w) >= 3:
            main, parts = main[:-len(w)], [w] + parts
            break
    if parts and parts[0] in cfg["base_words"]:
        if main in acids:  # T1-03 去盐过头：枸橼酸钾去掉钾只剩"枸橼酸"（阴离子本身），药是整个盐，不拆
            return full, None
        for w in acids:  # 倍他米松磷酸钠：金属前面还有半个盐（磷酸），一起去掉，主名是倍他米松
            if main.endswith(w) and len(main) - len(w) >= 3:
                main, parts = main[:-len(w)], [w] + parts
                break
    for w in acids:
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
def _en_form_tokens(en: str) -> list[str]:
    """英文名去括号、去结尾剂型词以后的词（盐还在）。"""
    s = unicodedata.normalize("NFKC", en or "")
    s = re.sub(r"[(\[][^)\]]*[)\]]", " ", s).lower()
    tokens = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", s)
    if tokens:  # 官方写法里剂型词和药名粘在一起：ertugliflozintablets
        tokens[-1] = re.sub(r"(tablets?|tabletse|capsules?|injection)$", "", tokens[-1]) if len(tokens[-1]) > 9 else tokens[-1]
        tokens = [t for t in tokens if t]
    while len(tokens) > 1 and all(x in EN_FORM_TOK for x in tokens[-1].split("-")):  # 连字符写的剂型也算（extended-release）
        tokens.pop()
    if len(tokens) > 1 and tokens[-1] == "for":  # "... for Injection"：剂型去掉后剩下的 for
        tokens.pop()
    return tokens


def en_full_key(en: str) -> str:
    """只去剂型、不去盐的英文整名（甲类"整名对上"、乙类查盐的母体用）。"""
    return objects.normalize_name(" ".join(_en_form_tokens(en)))


def en_info(en: str) -> dict:
    raw = unicodedata.normalize("NFKC", en or "")
    tokens = _en_form_tokens(en)
    whole = list(tokens)
    has_salt = False
    while len(tokens) > 1 and tokens[-1] in EN_SALT_TOK:
        tokens.pop()
        has_salt = True
    if len(tokens) > 1 and tokens[0] in EN_SALT_TOK and tokens[1] not in EN_INORG_TOK:
        tokens.pop(0)
        has_salt = True
    if has_salt and all(t in EN_SALT_TOK | EN_ION_TOK for t in tokens):  # T1-03 去盐过头：醋酸钙去完只剩 calcium，药是整个盐，不拆
        tokens, has_salt = whole, False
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
    elif RADIO.search(pair["cn"]) or RADIO.search(raw_en):  # 放射性标记的（氟[18F]化钠、氯化锶[89Sr]）：去掉标记就成了普通的氟化钠、氯化锶，连错（T1-03 抽检）
        p["skip"] = "skipped_radiolabel"
    elif "细胞" in pair["cn"] and re.search(r"\bcells?\b", raw_en, re.I):  # 泛称（自体 NK 细胞）不是一个药，不对到具体产品（12-02 抽检拿不准那条）
        p["skip"] = "skipped_generic_cells"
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
        idx = getattr(resolver, "idx", None)
        clash = alias_conflict(best, r["identity"], idx) if r["status"] == "matched" else None
        if clash:  # T1-03 别名落错药：只出候选
            g.update(status="candidate", object_id=None, candidate_object=oid, anchor=anchor, en_key=best, identity=r["identity"], resolve=r["result"],
                     reason=clash)
            continue
        if existing.get("ok") is not None:
            target = ok_target(r, anchor, objects.object_id("drug", "name", best), existing, accept_names(best, r["identity"], idx))
            if target is None:  # 目标不是认上的药：只出候选，不写中文名、不连受理号和名单、不新建认药（M68，产品 12-02）
                st = existing["state"].get(oid) or "还没有认药结果"
                why = f"对上的药还不是认上的药（认药状态：{st}），只出候选"
                if existing.get("anchor_objs", {}).get(anchor):  # 锚点上有认上的对象，但名字都不是这个药（品牌名，可能是复方）
                    why = "锚点上认上的对象只有品牌或别的写法（如复方品牌），不连，只出候选：" + "、".join(existing["names"].get(t, t) for t in existing["anchor_objs"][anchor][:3])
                g.update(status="candidate", object_id=None, candidate_object=oid, anchor=anchor, en_key=best, identity=r["identity"], resolve=r["result"],
                         reason=why)
                continue
            oid = target
        g.update(status="matched" if r["status"] == "matched" else "new", object_id=oid, anchor=anchor, en_key=best,
                 identity=r["identity"], resolve=r["result"], reason="")
    return groups


def ok_target(r: dict, anchor: str, name_oid: str, existing: dict, accept: set[str] | None = None) -> str | None:
    """英文名对到的药对象里，哪个是"认上的药"（最新 drug.identity 是 matched）。没有就是 None。
    accept（T1-03，连到复方品牌）：给了就只连名字是这个药的对象——英文名自己的对象（认上了、锚点相同）优先，其次锚点上名字在 accept 里的
    （英文名、锚点的规范名）；锚点上只有品牌名对象（Taclonex、Lotrel 这类复方品牌也挂在单药节点上）就不连。不给 accept 是旧口径。"""
    ok = existing["ok"]
    if r["status"] == "matched":
        if anchor.startswith("object:"):
            t = anchor.split(":", 1)[1]
            return t if t in ok else None
        if accept is not None and "anchor_objs" in existing:
            if name_oid in ok and existing["anchor_of"].get(name_oid) == anchor:
                return name_oid
            return next((t for t in existing["anchor_objs"].get(anchor, []) if existing["names"].get(t) in accept), None)
        t = existing["by_anchor"].get(anchor)
        if t and t in ok:
            return t
    return name_oid if name_oid in ok else None


def anchor_names(identity: dict, idx) -> set[str]:
    """锚点的规范名（规范化后）：骨架节点名、NCI 概念名、ChEMBL 首选名。"""
    a, out = (identity or {}).get("anchor") or {}, set()
    if idx is None:
        return out
    if a.get("type") == "skeleton":
        out |= {idx.skel_name.get(n) for n in a.get("node_ids") or []}
    elif a.get("type") == "ncit":
        out.add((idx.ncit_info.get(str(a.get("code", "")).upper()) or {}).get("name"))
    elif a.get("type") == "chembl":
        out.add((idx.chembl_info.get(str(a.get("chembl_id", "")).upper()) or {}).get("name"))
    return {objects.normalize_name(n) for n in out if n}


def accept_names(key: str, identity: dict, idx) -> set[str]:
    return {key} | anchor_names(identity, idx)


def alias_conflict(key: str, identity: dict, idx) -> str | None:
    """T1-03 别名落错药：英文名在 NCI 术语库里自己是一个概念，锚点的规范名是另一个概念（泽贝妥单抗 zuberitamab 被骨架别名挂在利妥昔单抗名下）。
    两边都在 NCI 里、又没有共同的概念，才算挂错；查不到的不判。"""
    if idx is None:
        return None
    names = anchor_names(identity, idx)
    if not names or key in names:
        return None
    mine = set(idx.ncit_names.get(key) or ())
    theirs = set().union(*(set(idx.ncit_names.get(n) or ()) for n in names))
    if mine and theirs and not mine & theirs:
        return f"英文名 {key} 在 NCI 术语库里是另一个药，和对上的药（{'、'.join(sorted(names))}）不是同一个概念，别名可能挂错了，只出候选"
    return None


# ── 两个新小类（项目经理 12-02 补）：甲 整名对上、乙 去盐连母体（公开库明写）──────────────────────
FULL_SUBCLASS = "cn_generic/hymlj_fullname"  # 甲：目录集原件里中英文并排，英文只去剂型、不去盐，整名对上认上的药
SALT_SUBCLASS = "cn_generic/salt_parent"     # 乙：去了盐的组，只有公开库（ChEMBL 母体与盐对应）明写母体的才连母体
SALT_PARENT_FILE = Path("/data/reference/chembl/salt_parent_chembl37.json")  # ops/chembl_salt_parent.py 从 ChEMBL 只读导出


def load_salt_parent(path: Path | None = None) -> dict:
    """{英文名（规范化）: [[盐的 ChEMBL 号, 母体 ChEMBL 号, 母体名（规范化）], ...]}；文件没有就是空（乙类一条都不连，全留候选）。"""
    p = Path(path or SALT_PARENT_FILE)
    return json.loads(p.read_text(encoding="utf-8"))["names"] if p.exists() else {}


def _by_name(existing: dict) -> dict[str, list[str]]:
    if "_by_name" not in existing:
        rev = defaultdict(list)
        for o, n in existing.get("names", {}).items():
            rev[n].append(o)
        existing["_by_name"] = {n: sorted(v) for n, v in rev.items()}
    return existing["_by_name"]


def whole_name_target(key: str, existing: dict) -> str | None:
    """名字（规范化）整个等于 key 的认上的药：drug:name:key 优先，其次唯一的一个；几个对不清就是 None。"""
    own = objects.object_id("drug", "name", key)
    if own in existing["ok"]:
        return own
    hits = _by_name(existing).get(key, [])
    return hits[0] if len(hits) == 1 else None


def parent_target(parent_id: str, parent_name: str, existing: dict) -> str | None:
    """母体（ChEMBL 号、名字）落到哪个认上的药：锚在这个 ChEMBL 节点上、名字就是母体名的；其次名字整个是母体名的。"""
    for t in existing.get("anchor_objs", {}).get("skeleton:" + parent_id, []):
        if existing["names"].get(t) == parent_name:
            return t
    return whole_name_target(parent_name, existing)


def apply_salt_parent(groups: dict[str, dict], table: dict, existing: dict) -> None:
    """乙类：中文主名是去了盐的组（salt_confirmed），不再靠字面去盐连药——只有公开库写明"这个盐的母体是 X"、X 又是认上的药，才连到 X；
    公开库没写、写了几个母体、母体还不是认上的药，一律留候选（不进抽检分母、不写）。"""
    for g in groups.values():
        if not g.get("salt_confirmed") or g.get("status") not in (*STATUS_OK, "candidate"):
            continue
        hits = {(par, pname) for p in g["pairs"] for _, par, pname in table.get(en_full_key(p["en"]), [])}
        salts = sorted({en_full_key(p["en"]) for p in g["pairs"] if table.get(en_full_key(p["en"]))})
        target = parent_target(*next(iter(hits)), existing) if len(hits) == 1 else None
        if target:
            par, pname = next(iter(hits))
            g.update(status="matched", object_id=target, anchor="chembl_parent:" + par, subclass=SALT_SUBCLASS, en_key=pname,
                     reason=f"公开库（ChEMBL 37）写明 {salts[0]} 的母体是 {pname}（{par}）")
        else:
            why = ("公开库没写这个盐的母体" if not hits else f"公开库写了 {len(hits)} 个母体" if len(hits) > 1 else "母体还不是认上的药")
            g.update(status="candidate", object_id=None, subclass=SALT_SUBCLASS, reason=f"去盐连母体：{why}，留候选")


def fullname_items(prepared: list[dict], existing: dict) -> dict[str, dict]:
    """甲类：目录集（cde_hymlj）每个中文整名（去剂型、不去盐）一条：英文也只去剂型，整名对上一个认上的药。同一个中文整名对出不同的药就留候选。
    返回 {中文整名: {status: matched|candidate, object_id, pairs, keys, reason}}。"""
    items: dict[str, dict] = {}
    for p in prepared:
        if p["skip"] or p["source"] != "cde_hymlj":
            continue
        k = en_full_key(p["en"])
        it = items.setdefault(p["cn_info"]["full"], {"pairs": [], "keys": set(), "targets": set()})
        it["pairs"].append(p)
        it["keys"].add(k)
        t = whole_name_target(k, existing)
        if t:
            it["targets"].add(t)
    for cn, it in items.items():
        if len(it["targets"]) == 1:
            it.update(status="matched", object_id=next(iter(it["targets"])), reason="英文整名（只去剂型）对上认上的药", subclass=FULL_SUBCLASS)
        else:
            it.update(status="candidate", object_id=None, subclass=FULL_SUBCLASS,
                      reason="英文整名没对上认上的药" if not it["targets"] else "同一个中文名对出几个药")
    return items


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

    def __init__(self, index: dict[str, dict], cfg: dict, en_resolver=None, existing: dict | None = None, exact: dict | None = None):
        self.index, self.cfg, self.en_resolver, self.existing = index, cfg, en_resolver, existing or {"objects": set(), "by_anchor": {}}
        self.exact = exact or {}            # 甲类：中文整名（带盐）→ 对上的药，先查它
        self.new_en: dict[str, str] = {}   # 补充条里要新建的药对象：对象号 → 英文键
        self.en_route = True                # 纯英文名走 M52 这条路（小类 cn_generic/en_generic）开不开
        self.en_hits: dict[str, dict] = {}  # 这条路对上的：英文键 → {object_id, name, identity}（抽检用）

    def find(self, name: str) -> dict | None:
        info = cn_clean(name, self.cfg)
        if info["flags"] or not info["full"]:
            return None
        if CJK.search(info["full"]):
            if info["full"] in self.exact:  # 整名（带盐）对上的更具体，先用
                e = self.exact[info["full"]]
                return {"object_id": e["object_id"], "via": "cn_fullname", "cn_main": info["full"], "pair": e["pair"]}
            for k in (info["main"], info["full"]):
                if k in self.index:
                    e = self.index[k]
                    return {"object_id": e["object_id"], "via": "cn_generic", "cn_main": e["cn_main"], "pair": e["pair"]}
            return None
        if self.en_resolver and self.en_route and re.fullmatch(r"[A-Za-z][A-Za-z \-']{3,}", info["full"]):
            ei = en_info(info["full"])
            if ei["combo"] or not ei["key"]:
                return None
            r = self.en_resolver(ei["key"], info["full"])
            if r["status"] != "matched":
                return None
            idx = getattr(self.en_resolver, "idx", None)
            if alias_conflict(ei["key"], r["identity"], idx):
                return None
            if self.existing.get("ok") is not None:
                oid = ok_target(r, r["anchor_id"], objects.object_id("drug", "name", ei["key"]), self.existing, accept_names(ei["key"], r["identity"], idx))
                if oid is None:
                    return None
                self.en_hits.setdefault(ei["key"], {"object_id": oid, "name": info["full"], "identity": r["identity"]})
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
    names = {r[0]: r[1] for r in conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE kind='drug'"))}
    by_anchor, ok, state, anchor_of, anchor_objs = {}, set(), {}, {}, defaultdict(list)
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
            anchor_of[r.subject_id] = a
            if not a.startswith("object:"):
                anchor_objs[a].append(r.subject_id)
                by_anchor.setdefault(a, r.subject_id)
                if r.subject_id < by_anchor[a]:
                    by_anchor[a] = r.subject_id
    return {"objects": set(names), "by_anchor": by_anchor, "ok": ok, "state": state, "anchor_of": anchor_of,
            "anchor_objs": {a: sorted(v) for a, v in anchor_objs.items()},
            "names": {o: objects.normalize_name(names.get(o) or "") for o in ok}}  # 认上的药的名字（规范化），挑连哪个对象时比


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
SINGLE = {"app.drug_diff", "reg.drug_diff"}
M61_PREDICATES = sorted(MULTI | SINGLE)
META = ["m61_batch", "m61_prior", "m61_revoke", "m61_restore", "revoked"]  # 记账字段：比"同值"时不算
KEYED_BY_OBJECT = ("reg.drug", "app.drug_cn")  # 一个对象上几条，按值里的 object_id 各算各的最新一条


def _core(value: dict) -> dict:
    return {k: v for k, v in (value or {}).items() if k not in META}


def claim_key(subject: str, predicate: str, value: dict) -> tuple:
    """撤回、恢复时"同一个位置"的键：名单、受理号连药按（对象、说法、连到的药）；中文名按（对象、说法、值）；其余按（对象、说法）。"""
    if predicate in KEYED_BY_OBJECT:
        return (subject, predicate, (value or {}).get("object_id"))
    if predicate == "drug.name_cn":
        return (subject, predicate, json.dumps(_core(value), sort_keys=True, ensure_ascii=False))
    return (subject, predicate)


def _prior(conn, claim: dict) -> int | None:
    """这条要盖住的那条（同一个位置上现在最新的一条）的编号：撤回时把它原样再追加一遍。"""
    v = claim["value"]
    if claim["predicate"] in KEYED_BY_OBJECT:
        return conn.execute(text("SELECT claim_id FROM atlas_claims WHERE subject_id=:s AND predicate=:p AND value->>'object_id' = :o ORDER BY claim_id DESC LIMIT 1"),
                            {"s": claim["subject_id"], "p": claim["predicate"], "o": v.get("object_id")}).scalar()
    if claim["predicate"] == "drug.name_cn":
        return None
    return conn.execute(text("SELECT claim_id FROM atlas_claims WHERE subject_id=:s AND predicate=:p ORDER BY claim_id DESC LIMIT 1"),
                        {"s": claim["subject_id"], "p": claim["predicate"]}).scalar()


def _stamped(conn, claim: dict, batch: str | None) -> dict:
    value = _core(claim["value"])
    if batch:
        value.update(m61_batch=batch, m61_prior=_prior(conn, claim))
    return {"version_id": None, **claim, "value": value}


def append_multi(conn, claim: dict, batch: str | None = None) -> bool:
    """一个对象上可以有几条不同值的说法；同值不再追加（比的是去掉批次等记账字段后的值，只看这个值最新的一条：被撤回过的再写要追加）。
    batch：这次写入的批次号，记在值里（m61_batch），盖住的那条记在 m61_prior；按批次撤回靠它们。"""
    row = conn.execute(text("SELECT value FROM atlas_claims WHERE subject_id=:s AND predicate=:p AND (value - CAST(:m AS text[])) = CAST(:v AS jsonb) "
                            "ORDER BY claim_id DESC LIMIT 1"),
                       {"s": claim["subject_id"], "p": claim["predicate"], "m": META, "v": json.dumps(_core(claim["value"]), ensure_ascii=False)}).first()
    if row and not (row[0] or {}).get("revoked"):
        return False
    return objects.append_claim(conn, _stamped(conn, claim, batch))


def append_single(conn, claim: dict, batch: str | None = None) -> bool:
    """一个对象上只有一条算数的说法（最新一条）：最新一条去掉记账字段后同值、又没被撤回，就不追加。"""
    row = conn.execute(text("SELECT value FROM atlas_claims WHERE subject_id=:s AND predicate=:p ORDER BY claim_id DESC LIMIT 1"),
                       {"s": claim["subject_id"], "p": claim["predicate"]}).first()
    if row and _core(row[0]) == _core(claim["value"]) and not (row[0] or {}).get("revoked"):
        return False
    return objects.append_claim(conn, _stamped(conn, claim, batch))


# ── 按批次撤回、恢复（T1-03；照 drug_identity 的 revoke-layer / restore-layer：只追加，原来那条不改不删）──────────────
def latest_by_key(claims: list[dict]) -> dict[tuple, dict]:
    out = {}
    for c in sorted(claims, key=lambda c: c["claim_id"]):
        out[claim_key(c["subject_id"], c["predicate"], c["value"])] = c
    return out


def revoke_plan(claims: list[dict], priors: dict[int, dict], batch: str, by: str, at: str) -> list[dict]:
    """claims：这批碰过的对象上 M61 那几种说法的全部行；priors：被这批盖住的那些行（按编号）。纯函数。
    这批写的、现在还是那个位置上最新一条的，追加一条：盖住的那条原样再来一遍（有的话：比如名单上 M20 原来那条），没有就追加一条同值、标 revoked 的
    （药对子标"已撤销"，等人核清单就不列了）。后来又被盖过的不动。"""
    plan = []
    for c in latest_by_key(claims).values():
        v = c["value"] or {}
        if v.get("m61_batch") != batch:  # 不是这批的，或这批的已经被后来的盖住了
            continue
        stamp = {"batch": batch, "by": by, "at": at, "revokes_claim_id": c["claim_id"]}
        prior = priors.get(v.get("m61_prior")) if v.get("m61_prior") else None
        if prior:
            value = {k: x for k, x in (prior["value"] or {}).items() if k not in ("m61_revoke", "m61_restore")} | {"m61_revoke": stamp}
            method = prior["method"]
        else:
            value = {**_core(v), "revoked": True, "m61_revoke": stamp}
            if c["predicate"] == "drug.possibly_same":
                value["status"] = "已撤销"
            method = c["method"]
        plan.append({"subject_id": c["subject_id"], "predicate": c["predicate"], "value": value, "method": method, "quote": f"按 M61 批次 {batch} 撤回"})
    return plan


def restore_plan(claims: list[dict], originals: dict[int, dict], batch: str, by: str, at: str) -> list[dict]:
    """撤销撤回：位置上最新一条是这批的撤回（m61_revoke.batch）的，把被撤的那条（按编号）原样再追加一遍，带 m61_restore。纯函数。"""
    plan = []
    for c in latest_by_key(claims).values():
        rv = (c["value"] or {}).get("m61_revoke") or {}
        orig = originals.get(rv.get("revokes_claim_id")) if rv.get("batch") == batch else None
        if not orig:
            continue
        value = {k: x for k, x in (orig["value"] or {}).items() if k not in ("m61_revoke", "m61_restore")}
        value["m61_restore"] = {"batch": batch, "by": by, "at": at, "restores_claim_id": c["claim_id"]}
        plan.append({"subject_id": c["subject_id"], "predicate": c["predicate"], "value": value, "method": orig["method"], "quote": f"恢复 M61 批次 {batch}"})
    return plan


def _claims_of(conn, ids: list[int]) -> dict[int, dict]:
    ids = sorted({i for i in ids if i})
    rows = conn.execute(text("SELECT claim_id, subject_id, predicate, value, method FROM atlas_claims WHERE claim_id = ANY(:i)"), {"i": ids}).mappings() if ids else []
    return {r["claim_id"]: dict(r) for r in rows}


def _batch_claims(conn, batch: str) -> list[dict]:
    """这批碰过的对象上，M61 那几种说法的全部行（判断"现在是不是最新一条"要看全）。"""
    subjects = [r[0] for r in conn.execute(text(
        "SELECT DISTINCT subject_id FROM atlas_claims WHERE predicate = ANY(:p) AND (value->>'m61_batch' = :b OR value->'m61_revoke'->>'batch' = :b)"),
        {"p": M61_PREDICATES, "b": batch})]
    if not subjects:
        return []
    return [dict(r) for r in conn.execute(text("SELECT claim_id, subject_id, predicate, value, method FROM atlas_claims WHERE subject_id = ANY(:s) AND predicate = ANY(:p)"),
                                          {"s": subjects, "p": M61_PREDICATES}).mappings()]


def _read_ledger(batch: str, ledger_dir: Path | None) -> list[dict]:
    p = Path(ledger_dir or LEDGER_DIR) / f"{batch}.pairs.jsonl"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


def undo_batch(engine, batch: str, by: str = "", apply: bool = False, restore: bool = False, sample: int | None = None, seed: int = 20261202,
               ledger_dir: Path | None = None) -> dict:
    """revoke：按批次撤回这批写的中文名、受理号连药、名单连药、药对子和两种"对不上"（只追加），对子表照写前的样子还原。
    restore（restore=True）：撤销那次撤回，原样再追加一遍，对子表照写成的样子再写。不带 --apply 只预演；--sample N --seed S 随机一小批（只管说法）。"""
    from core_engine.drug_identity import _now, random_batch

    if apply and not by.strip():
        raise ValueError("--apply 要带 --by（谁执行的）")
    at = _now()
    with engine.connect() as conn:
        conn.execute(text("SET statement_timeout = '300s'"))
        claims = _batch_claims(conn, batch)
        if restore:
            ids = [((c["value"] or {}).get("m61_revoke") or {}).get("revokes_claim_id") for c in claims]
            plan = restore_plan(claims, _claims_of(conn, ids), batch, by.strip(), at)
        else:
            plan = revoke_plan(claims, _claims_of(conn, [(c["value"] or {}).get("m61_prior") for c in claims]), batch, by.strip(), at)
        ledger = _read_ledger(batch, ledger_dir)
        table = pairs_ledger_plan(ledger, _pair_rows(conn) if ledger else {}, "after" if restore else "before")
    total = len(plan)
    plan = [p for _, p in random_batch([(f"{p['subject_id']}|{p['predicate']}|{n}", p) for n, p in enumerate(plan)], sample, seed)]
    added = 0
    if apply and (plan or table):
        with engine.begin() as conn:
            conn.execute(text("SET LOCAL statement_timeout = '600s'"))
            for p in plan:
                conn.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method, version_id, quote) VALUES (:s, :p, CAST(:v AS jsonb), :m, NULL, :q)"),
                             {"s": p["subject_id"], "p": p["predicate"], "v": json.dumps(p["value"], ensure_ascii=False), "m": p["method"], "q": p["quote"][:300]})
                added += 1
            if not sample:  # 对子表跟着整批动；随机一小批时只动说法
                for op, row in table:
                    if op == "delete":
                        conn.execute(text("DELETE FROM atlas_cn_pairs WHERE cn_full=:cn_full AND en_raw=:en_raw AND source=:source AND source_record_id=:source_record_id"), row)
                    else:
                        conn.execute(text(UPSERT_PAIR), row)
    return {"batch": batch, "action": "restore" if restore else "revoke", "claims_total": total, "claims_this_run": len(plan),
            "by_predicate": dict(Counter(p["predicate"] for p in plan)), "pairs_table": dict(Counter(op for op, _ in table)), "ledger_rows": len(ledger),
            "claims_added": added, "dry_run": not apply, "sample": sample, "seed": seed}


def batches(engine) -> dict:
    """库里 M61 写过的批次：每批各种说法几条、现在还算数的几条、撤回过几条（只读）。"""
    with engine.connect() as conn:
        conn.execute(text("SET statement_timeout = '300s'"))
        rows = conn.execute(text("SELECT value->>'m61_batch' AS b, predicate, count(*) FROM atlas_claims WHERE predicate = ANY(:p) AND value ? 'm61_batch' GROUP BY 1, 2"),
                            {"p": M61_PREDICATES}).all()
        rv = conn.execute(text("SELECT value->'m61_revoke'->>'batch' AS b, count(*) FROM atlas_claims WHERE predicate = ANY(:p) AND value ? 'm61_revoke' GROUP BY 1"),
                          {"p": M61_PREDICATES}).all()
    out = defaultdict(lambda: {"written": {}, "revoke_claims": 0})
    for b, p, n in rows:
        out[b]["written"][p] = n
    for b, n in rv:
        out[b]["revoke_claims"] = n
    return {"batches": dict(out)}


def ensure_drug(conn, oid: str, key: str, name: str) -> bool:
    exists = conn.execute(text("SELECT 1 FROM atlas_objects WHERE object_id=:o"), {"o": oid}).first()
    if not exists:
        objects._upsert_object(conn, {"object_id": oid, "kind": "drug", "id_scheme": "name", "id_value": key, "name": name})
    return not exists


LEDGER_DIR = Path("/data/atlas-audit/m61-batches")  # 对子表每批写入前后的样子（按批次撤回对子表时照它还原）
PAIR_COLS = ("cn_full", "cn_main", "salt", "forms", "en_raw", "en_key", "en_alias", "source", "source_record_id", "version_id", "quote", "status",
             "drug_object_id", "anchor", "reason")
PAIR_KEY = ("cn_full", "en_raw", "source", "source_record_id")
UPSERT_PAIR = ("INSERT INTO atlas_cn_pairs (cn_full, cn_main, salt, forms, en_raw, en_key, en_alias, source, source_record_id, version_id, quote, status, "
               "drug_object_id, anchor, reason) VALUES (:cn_full, :cn_main, :salt, CAST(:forms AS jsonb), :en_raw, :en_key, CAST(:en_alias AS jsonb), :source, "
               ":source_record_id, :version_id, :quote, :status, :drug_object_id, :anchor, :reason) ON CONFLICT (cn_full, en_raw, source, source_record_id) DO UPDATE "
               "SET cn_main=EXCLUDED.cn_main, salt=EXCLUDED.salt, forms=EXCLUDED.forms, en_key=EXCLUDED.en_key, en_alias=EXCLUDED.en_alias, "
               "version_id=EXCLUDED.version_id, quote=EXCLUDED.quote, status=EXCLUDED.status, drug_object_id=EXCLUDED.drug_object_id, anchor=EXCLUDED.anchor, "
               "reason=EXCLUDED.reason, last_seen=CURRENT_DATE")


def _pair_rows(conn) -> dict[tuple, dict]:
    """对子表现在的样子：唯一键 → 一行（forms、en_alias 是 JSON 文本，和写入时同一个样子）。"""
    out = {}
    for r in conn.execute(text(f"SELECT {', '.join(PAIR_COLS)} FROM atlas_cn_pairs")).mappings():
        d = dict(r)
        d["forms"], d["en_alias"] = json.dumps(d["forms"], ensure_ascii=False), json.dumps(d["en_alias"], ensure_ascii=False)
        out[tuple(d[k] for k in PAIR_KEY)] = d
    return out


def write_pairs_table(conn, groups: dict, prepared: list[dict], batch: str | None = None, ledger_dir: Path | None = None) -> int:
    """对子表是派生表（V063：可整张重建），按唯一键写入。带 batch 时，写之前把这批要碰的行原来的样子、写成的样子记进 ledger_dir/<批次>.pairs.jsonl：
    按批次撤回时照"原来的样子"还原（原来没有就删掉这行），恢复时照"写成的样子"再写一遍。说法（claims）那边是只追加的撤回。"""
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
                     "source": p["source"], "source_record_id": p["record"], "version_id": p.get("version_id"), "quote": (p.get("quote") or "")[:500], "status": status,
                     "drug_object_id": (g or {}).get("object_id"), "anchor": (g or {}).get("anchor"), "reason": (g or {}).get("reason") or p["skip"]})
    if rows and batch:
        before = _pair_rows(conn)
        d = Path(ledger_dir or LEDGER_DIR)
        d.mkdir(parents=True, exist_ok=True)
        with (d / f"{batch}.pairs.jsonl").open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps({"key": [r[k] for k in PAIR_KEY], "before": before.get(tuple(r[k] for k in PAIR_KEY)), "after": r}, ensure_ascii=False) + "\n")
    if rows:
        conn.execute(text(UPSERT_PAIR), rows)
    return len(rows)


def pairs_ledger_plan(entries: list[dict], now: dict[tuple, dict], to: str) -> list[tuple[str, dict]]:
    """对子表按批次撤回（to=before）或恢复（to=after）要做的事：只动现在还是"另一头样子"的行（后来又被别的批次改过的不碰）。
    返回 [(upsert|delete, 行)]。纯函数。"""
    other = "after" if to == "before" else "before"
    cmp = ("cn_main", "status", "drug_object_id", "anchor", "reason")
    plan = []
    for e in entries:
        cur, want, was = now.get(tuple(e["key"])), e[to], e[other]
        if (cur is None) != (was is None) or (cur and any(cur.get(k) != was.get(k) for k in cmp)):
            continue
        if want is None:
            plan.append(("delete", dict(zip(PAIR_KEY, e["key"], strict=True))))
        else:
            plan.append(("upsert", want))
    return plan


def write_drug_claims(conn, groups: dict, batch: str | None = None, with_pairs: bool = True, full: dict | None = None) -> dict:
    """with_pairs：pending_multi 组（一个中文名对出两个药）写 drug.possibly_same 给人核。按小类过门写的那一遍不写（它们不在抽检里）。
    full：甲类（整名对上），中文名带盐整个写上（name 是中文整名，route=fullname）。"""
    stat, cache = Counter(), {}
    for cn, it in (full or {}).items():
        if it.get("status") not in STATUS_OK:
            continue
        for p in {(p["cn"], p["en"], p["source"]): p for p in it["pairs"]}.values():
            value = {"name": cn, "salt": p["cn_info"]["salt"], "official_name": p["cn"], "forms": p["cn_info"]["forms"], "en": p["en"], "route": "fullname",
                     "pair": {"source": p["source"], "record": p["record"]}}
            if append_multi(conn, {"subject_id": it["object_id"], "predicate": "drug.name_cn", "value": value, "method": "registry", "version_id": p.get("version_id"),
                                   "quote": (p.get("quote") or "")[:300], "source_date": (p.get("source_date") or None)}, batch):
                stat["drug.name_cn"] += 1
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
                                       "version_id": p.get("version_id"), "quote": (p.get("quote") or "")[:300], "source_date": (p.get("source_date") or None)}, batch):
                    stat["drug.name_cn"] += 1
        elif g.get("status") == "pending_multi" and with_pairs:
            objs = sorted(set(g["objects"].values()))
            objs = [o for o in objs if conn.execute(text("SELECT 1 FROM atlas_objects WHERE object_id=:o"), {"o": o}).first()]  # 不新建药对象
            for a in objs:
                for b in objs:
                    # object_id 是等人核清单（judgments.pending）读的那一栏；原来只写了 other，清单读不到（T1-03 顺手改）
                    pair = lambda x, y, g=g: {"status": "待人核", "object_id": y, "other": y, "reason": "同一个中文名对出两个英文名", "cn": g["main"], "keys": sorted(g["keys"])}  # noqa: E731
                    if a < b and append_multi(conn, {"subject_id": a, "predicate": "drug.possibly_same", "method": "registry", "quote": g["main"], "value": pair(a, b)}, batch):
                        stat["drug.possibly_same"] += 1
                        append_multi(conn, {"subject_id": b, "predicate": "drug.possibly_same", "method": "registry", "quote": g["main"], "value": pair(b, a)}, batch)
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
def link_applications(conn, lookup: Lookup, apply: bool, batch: str | None = None) -> dict:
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
        if hit["via"] == "en_generic" and hit["cn_main"] in lookup.en_hits:  # 抽检时给出原件（哪几个受理号）
            recs = lookup.en_hits[hit["cn_main"]].setdefault("records", [])
            if len(recs) < 3:
                recs.append(sid)
        had = old.get(sid)
        if had:
            stat["both_routes"] += 1
        if had and hit["object_id"] not in had:
            stat["differ"] += 1
        if apply:
            if append_multi(conn, {"subject_id": sid, "predicate": "app.drug_cn", "method": "registry", "quote": name[:300],
                                   "value": {"object_id": hit["object_id"], "name": name, "cn_main": hit["cn_main"], "via": hit["via"], "pair": hit["pair"]}}, batch):
                stat["app.drug_cn"] += 1
            if had and hit["object_id"] not in had:
                if append_single(conn, {"subject_id": sid, "predicate": "app.drug_diff", "method": "registry", "quote": name[:300],
                                        "value": {"app_drug": sorted(had), "cn_generic": [hit["object_id"]]}}, batch):
                    stat["app.drug_diff"] += 1
        else:  # 预演：照写的时候会写几条来数（同值已有的不算；这一步只读）
            stat["would_link_" + hit["via"]] += 1
    stat["not_should_match"] = sum(1 for sid in names if types.get(sid, "").strip('"') in ("中药", "中药材", "药用辅料", "体外诊断试剂"))
    return dict(stat)


def link_regulatory(conn, lookup: Lookup, apply: bool, batch: str | None = None) -> dict:
    names = read_latest(conn, "reg.drug_name")
    lists = read_latest(conn, "reg.list")
    routes = defaultdict(lambda: {"dev_code": {}, "application": {}})
    for r in conn.execute(text("SELECT DISTINCT ON (subject_id, value->>'object_id') subject_id, value FROM atlas_claims WHERE predicate='reg.drug' "
                               "ORDER BY subject_id, value->>'object_id', claim_id DESC")):
        if r.value.get("revoked"):  # 按批次撤回了的不算
            continue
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
                if append_multi(conn, {"subject_id": sid, "predicate": "reg.drug", "value": v, "method": "registry", "quote": name[:300]}, batch):
                    stat["reg.drug"] += 1
            if diff and append_single(conn, {"subject_id": sid, "predicate": "reg.drug_diff", "value": diff, "method": "registry", "quote": name[:300]}, batch):
                stat["reg.drug_diff"] += 1
        elif route_c:
            stat["would_write_reg.drug_values"] += len(values)
    return dict(stat)


# ── 跑一遍 ────────────────────────────────────────────────────────────
EN_SUBCLASS = "cn_generic/en_generic"  # 受理号、名单里纯英文药名走 M52 那条路


def subclass_of(g: dict) -> str:
    """抽检小类：去了盐的组是乙类（SALT_SUBCLASS）；其余按组里第一条对子的来源（登记平台 cde_ctr、化学药品目录集 cde_hymlj、受理信息括号代号 cde_xxgk）。"""
    return g.get("subclass") or "cn_generic/" + g["pairs"][0]["source"]


def run(engine, apply: bool = False, fabric: bool = True, records=None, sample: int | None = None, seed: int = 20261202,
        spot_out: str | None = None, ok_extra: set | None = None, subclasses: set | None = None, batch: str | None = None,
        by: str = "", keep: dict | None = None, ledger_dir: Path | None = None, salt_parent: Path | None = None) -> dict:
    """subclasses：只写这些小类（抽检过门的）；别的小类这一遍当候选，不写、不连；纯英文名那条路在 EN_SUBCLASS 里才开。空＝全部（旧口径）。
    --apply 要带 by（谁执行的）；batch 是这次写入的批次号（不给就按时间生成），写进每条说法，按批次撤回、恢复靠它（revoke / restore 命令）。
    keep：给抽检用，把组、查找表、现有药对象留下来。"""
    from core_engine import drug_identity

    if apply and not by.strip():
        raise ValueError("--apply 要带 --by（谁执行的）")
    if apply:
        batch = batch or "m61-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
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
    apply_salt_parent(groups, load_salt_parent(salt_parent), existing)  # 乙类
    full = fullname_items(prepared, existing)  # 甲类
    if subclasses is not None:  # 只写过门的小类
        for g in [*groups.values(), *full.values()]:
            if g.get("status") in STATUS_OK and subclass_of(g) not in subclasses:
                g["status"], g["reason"] = "not_in_subclasses", "这个小类没过抽检门，这一遍不写"
    sampled = None
    if sample:  # 只写随机抽到的对子：其余组这一遍当候选，不写、不连
        ok_keys = sorted(m for m, g in groups.items() if g.get("status") in STATUS_OK)
        sampled = set(random.Random(seed).sample(ok_keys, min(sample, len(ok_keys))))
        for m in ok_keys:
            if m not in sampled:
                groups[m]["status"], groups[m]["reason"] = "not_sampled", "这一遍只写随机抽到的对子"
    index = cn_index(groups)
    exact = {cn: {"object_id": it["object_id"], "pair": {"source": it["pairs"][0]["source"], "record": it["pairs"][0]["record"], "en": it["pairs"][0]["en"]}}
             for cn, it in full.items() if it["status"] in STATUS_OK}
    lookup = Lookup(index, cfg, resolver, existing, exact)
    lookup.en_route = subclasses is None or EN_SUBCLASS in subclasses
    out_spot = spot_table(groups, existing, spot_out, sampled) if spot_out else None
    ok_groups = [g for g in groups.values() if g.get("status") in STATUS_OK]
    ok_full = [it for it in full.values() if it["status"] in STATUS_OK]
    out = {"pairs_read": len(pairs), "pairs_usable": sum(1 for p in prepared if not p["skip"]), "skipped": dict(Counter(p["skip"] for p in prepared if p["skip"])),
           "cn_main_groups": len(groups), "groups_by_status": dict(Counter(g.get("status", "unresolved") for g in groups.values())),
           "index_size": len(index), "dry_run": not apply, "sample": sample, "seed": seed, "spot_table": out_spot,
           "subclasses": sorted(subclasses) if subclasses is not None else "全部", "batch": batch,
           "groups_by_subclass": dict(Counter(subclass_of(g) for g in ok_groups + ok_full)),
           "candidates_by_subclass": dict(Counter(subclass_of(g) for g in [*groups.values(), *full.values()] if g.get("status") == "candidate")),
           "fullname_items": dict(Counter(it["status"] for it in full.values())),
           "would_write_drug.name_cn": sum(len({(p["cn"], p["en"], p["source"]) for p in g["pairs"]}) for g in ok_groups + ok_full),
           "target_check": {"connect_to_linked_drug": sum(1 for g in groups.values() if g.get("status") in STATUS_OK or g.get("status") == "not_sampled"),
                            "downgraded_to_candidate": sum(1 for g in groups.values() if g.get("status") == "candidate")}}
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = '600s'"))
        if apply:
            out["pairs_rows"] = write_pairs_table(conn, groups, prepared, batch, ledger_dir or LEDGER_DIR)
            out["drug_claims"] = write_drug_claims(conn, groups, batch, with_pairs=subclasses is None, full=full)
        out["applications"] = link_applications(conn, lookup, apply, batch)
        if apply:
            cache = {}
            for oid, key in lookup.new_en.items():
                if ensure_drug(conn, oid, key, key):
                    out.setdefault("drug_claims", {})["new_drug_objects_en"] = out.get("drug_claims", {}).get("new_drug_objects_en", 0) + 1
                    write_identity_conn(conn, oid, resolver(key)["result"], cache)
        out["regulatory"] = link_regulatory(conn, lookup, apply, batch)
    if keep is not None:
        keep.update(groups=groups, lookup=lookup, existing=existing, idx=idx, full=full)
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


def spot(engine, n: int = 200, seed: int = 20261202, out: str | None = None, fabric: bool = True, records=None, salt_parent: Path | None = None) -> dict:
    """按小类随机抽检表（T1-03，不写库）：重跑一遍预演，对上的组按小类（来源）、纯英文名那条路单算一类，每类按固定种子各随机抽 n 条
    （random.Random(f"{seed}|{小类}")，种子写进表）。每行给原件（中文名、英文名、原话、记录号）和对到的药（对象、名字、锚点、锚点规范名），判定栏留空。"""
    import csv

    keep: dict = {}
    summary = run(engine, apply=False, fabric=fabric, records=records, keep=keep, salt_parent=salt_parent)
    groups, lookup, idx = keep["groups"], keep["lookup"], keep["idx"]
    by: dict[str, list] = defaultdict(list)
    for main, g in sorted([*groups.items(), *keep["full"].items()], key=lambda t: (t[0], subclass_of(t[1]))):
        if g.get("status") in STATUS_OK:
            by[subclass_of(g)].append((main, g))
    for key, h in sorted(lookup.en_hits.items()):
        by[EN_SUBCLASS].append((key, h))
    picked = []
    for sc in sorted(by):
        items = by[sc]
        for k, x in sorted(random.Random(f"{seed}|{sc}").sample(items, min(n, len(items))), key=lambda t: t[0]):
            ident = x.get("identity") or {}
            a = ident.get("anchor") or {}
            canon = " / ".join(sorted({idx.skel_name.get(i, "?") for i in a.get("node_ids") or []})) if a.get("type") == "skeleton" else (ident.get("matched_name") or "")
            if sc == EN_SUBCLASS:
                row = {"中文名": "", "原件中文名": "", "原件英文名": x["name"], "英文键": k, "来源": "受理号或名单里的英文药名", "记录号": " ".join(x.get("records", [])),
                       "原件原话": x["name"], "组内对子数": ""}
            else:
                p = x["pairs"][0]
                row = {"中文名": k, "原件中文名": p["cn"], "原件英文名": p["en"], "英文键": x.get("en_key") or " / ".join(sorted(x.get("keys", []))), "来源": p["source"],
                       "记录号": p["record"], "原件原话": (p.get("quote") or "").replace("\n", " | "), "组内对子数": len(x["pairs"])}
                if sc in (SALT_SUBCLASS, FULL_SUBCLASS):
                    ident, a, canon = {"via": x.get("reason", ""), "matched_name": ""}, {"route": x.get("anchor") or "fullname"}, ""
            own = existing_anchor = keep["existing"].get("anchor_of", {}).get(x.get("object_id"), "")
            if own.startswith("skeleton:"):
                existing_anchor = f"{own}（{idx.skel_name.get(own.split(':', 1)[1], '?')}）"
            picked.append({"小类": sc, **row, "目标药对象": x.get("object_id"), "锚点": json.dumps(a, ensure_ascii=False)[:160], "锚点规范名": canon,
                           "认药方式": f"{ident.get('via') or ''} {ident.get('matched_name') or ''}".strip(), "目标对象认药锚点": existing_anchor})
    with engine.connect() as conn:
        names = {r[0]: r[1] for r in conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:o)"), {"o": sorted({r["目标药对象"] for r in picked if r["目标药对象"]})})}
    for n_, r in enumerate(picked, 1):
        r["目标对象名"] = names.get(r["目标药对象"], "")
        r["序号"], r["判定"], r["说明"] = n_, "", ""
    cols = ["序号", "小类", "中文名", "原件中文名", "原件英文名", "英文键", "来源", "记录号", "原件原话", "组内对子数", "目标药对象", "目标对象名", "目标对象认药锚点", "锚点", "锚点规范名", "认药方式", "判定", "说明"]
    if out:
        with open(out, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows([{c: r.get(c, "") for c in cols} for r in picked])
    keys = ("groups_by_status", "groups_by_subclass", "candidates_by_subclass", "fullname_items", "skipped", "would_write_drug.name_cn", "applications", "regulatory")
    return {"sample": n, "seed": seed, "out": out, "subclasses": {sc: {"total": len(v), "sampled": min(n, len(v))} for sc, v in sorted(by.items())},
            "run": {k: summary.get(k) for k in keys}}


# ── 报数、抽样 ────────────────────────────────────────────────────────
def report(engine) -> dict:
    cfg = load_words()
    out = {}
    with engine.connect() as conn:
        conn.execute(text("SET statement_timeout = '120s'"))
        lists = read_latest(conn, "reg.list")
        live = ("SELECT subject_id, value FROM (SELECT DISTINCT ON (subject_id, value->>'object_id') subject_id, value FROM atlas_claims WHERE predicate='reg.drug' "
                "ORDER BY subject_id, value->>'object_id', claim_id DESC) t WHERE NOT (value ? 'revoked')")  # 按批次撤回了的不算
        matched = {r[0] for r in conn.execute(text(live))}
        cn_matched = {r[0] for r in conn.execute(text(live)) if "cn_generic" in (r[1].get("via") or [])}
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
        with_drug = {r[0] for r in conn.execute(text(
            "SELECT subject_id FROM (SELECT DISTINCT ON (subject_id, predicate, value->>'object_id') subject_id, value FROM atlas_claims "
            "WHERE predicate IN ('app.drug','app.drug_cn') ORDER BY subject_id, predicate, value->>'object_id', claim_id DESC) t WHERE NOT (value ? 'revoked')"))}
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
            "SELECT c.subject_id AS drug, c.value->>'official_name' AS cn, c.value->>'en' AS en, c.value->'pair' AS pair, c.quote FROM atlas_claims c "
            "WHERE c.predicate='drug.name_cn' AND NOT (c.value ? 'revoked') AND NOT EXISTS (SELECT 1 FROM atlas_claims r WHERE r.predicate='drug.name_cn' "
            "AND r.subject_id = c.subject_id AND r.claim_id > c.claim_id AND (r.value - CAST(:m AS text[])) = (c.value - CAST(:m AS text[])))"), {"m": META})]
    random.Random(seed).shuffle(rows)
    return {"n": min(n, len(rows)), "of": len(rows), "items": rows[:n]}


def main(argv=None) -> int:
    from db.session import get_engine

    ap = argparse.ArgumentParser(prog="python -m core_engine.cn_generic")
    ap.add_argument("command", choices=["run", "report", "sample", "spot", "revoke", "restore", "batches"])
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--no-fabric", action="store_true")
    ap.add_argument("--n", type=int, default=100)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--sample", type=int, help="run：只写随机抽到的 N 个对子（组）；spot：每个小类随机抽 N 条；revoke/restore：随机一小批")
    ap.add_argument("--spot-out", help="run：抽检表输出路径")
    ap.add_argument("--out", help="spot：抽检表输出路径（csv）")
    ap.add_argument("--subclasses", help="run：只写这些小类（逗号分隔，抽检过门的），如 cn_generic/cde_hymlj,cn_generic/en_generic")
    ap.add_argument("--batch", help="run --apply：这次写入的批次号（不给按时间生成）；revoke/restore：要撤回、恢复的批次")
    ap.add_argument("--by", default="", help="--apply 时必填：谁执行的")
    ap.add_argument("--ledger-dir", help="对子表写前写后的样子存哪（默认 /data/atlas-audit/m61-batches）")
    ap.add_argument("--salt-parent", help="乙类用的\"盐→母体\"对应文件（ops/chembl_salt_parent.py 导出；默认 /data/reference/chembl/salt_parent_chembl37.json）")
    args = ap.parse_args(argv)
    eng = get_engine()
    ledger = Path(args.ledger_dir) if args.ledger_dir else None
    sp = Path(args.salt_parent) if args.salt_parent else None
    try:
        if args.command == "run":
            out = run(eng, apply=args.apply, fabric=not args.no_fabric, sample=args.sample, seed=args.seed if args.sample else 20261202, spot_out=args.spot_out,
                      subclasses=set(args.subclasses.split(",")) if args.subclasses else None, batch=args.batch, by=args.by, ledger_dir=ledger, salt_parent=sp)
        elif args.command == "spot":
            out = spot(eng, args.sample or 200, args.seed, args.out, fabric=not args.no_fabric, salt_parent=sp)
        elif args.command in ("revoke", "restore"):
            if not args.batch:
                raise ValueError("要带 --batch（哪一批）")
            out = undo_batch(eng, args.batch, args.by, args.apply, args.command == "restore", args.sample, args.seed, ledger)
        elif args.command == "batches":
            out = batches(eng)
        elif args.command == "report":
            out = report(eng)
        else:
            out = sample(eng, args.n, args.seed)
    except ValueError as ex:
        print(json.dumps({"error": f"{args.command}_refused", "message": str(ex)[:300]}, ensure_ascii=False))
        return 2
    out["db"] = eng.url.database
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
