"""上市药企名单（M46）：人写的 ontology/listed_pharma.json 的读取、校验，和对普查盘里机构名的整名匹配。

文件是人写的真身：本模块只读，不改文件，不建对象，不写说法，库里只做 SELECT。
每次请求都重新读文件（只有几十 KB），所以改了名单不用重启；只有第一次加路由要重启 atlas-api。
对机构：只做整名相等（objects.normalize_name(org=True) 之后相等），不做模糊，不问模型。
"""
import json
import re
from pathlib import Path

from sqlalchemy import text

from core_engine import objects

LISTED_FILE = Path(__file__).resolve().parents[1] / "ontology" / "listed_pharma.json"
EXCHANGES = ("HKEX", "NASDAQ", "NYSE", "OTC", "SSE", "SZSE", "BSE")
# 类别：雷达按类筛用。药企以外的类别是原来在采的名单里混进来的（不删、照采），产品定
CATEGORIES = ("药企", "研发外包", "器械", "医疗服务", "健康服务", "医药流通", "其他", "重复柜台")
SOURCES = ("product_table", "hkex_builtin", "sec_builtin", "manual")
REQUIRED = ("name_cn", "name_en", "aliases", "exchange", "code", "source", "category",
            "cik", "hkex_stock_id", "cninfo_org_id", "subsidiaries")
CODE_PATTERN = {"HKEX": r"\d{5}", "SSE": r"\d{6}", "SZSE": r"\d{6}", "BSE": r"\d{6}",
                "NASDAQ": r"[A-Z][A-Z.\-]{0,5}", "OTC": r"[A-Z][A-Z.\-]{0,5}", "NYSE": r"[A-Z][A-Z.\-]{0,5}"}
CATEGORY_NOTE = "按名称初分，未核"  # 类别还没人核过的条目带这句；核过的去掉
BUILTIN_KEYS = {"HKEX": r"\d{5}", "US": r"[A-Z][A-Z.\-]{0,5}"}
# 新闻栏目（M64，可选）：一家公司的官网新闻栏目放在它的一行上（同一个 name_cn 只写一行）。
# mode：static 简单请求读列表页、browser 列表页靠脚本要用浏览器、rss 订阅源；body：store 存正文、title_only 只记标题日期链接
#（官网条款写明“未经书面许可不得使用/复制”的）；skip 写了就不读，写原因。
NEWS_MODES = ("static", "browser", "rss")
NEWS_BODY = ("store", "title_only")
MODES_TEXT, BODY_TEXT = "、".join(NEWS_MODES), "、".join(NEWS_BODY)


class ListedInvalid(Exception):
    """名单文件不合格：消息里写明哪一行。"""


def load(path: Path | None = None) -> dict:
    data = json.loads((path or LISTED_FILE).read_text(encoding="utf-8"))
    validate(data)
    return data


def validate(data: dict) -> None:
    if not isinstance(data, dict) or not str(data.get("version") or "").strip():
        raise ListedInvalid("version 缺失")
    rows = data.get("orgs")
    if not isinstance(rows, list):
        raise ListedInvalid("orgs 不是列表")
    seen, by_name, news_seen = set(), {}, set()
    for i, row in enumerate(rows):
        where = f"orgs[{i}] {row.get('name_cn') if isinstance(row, dict) else ''}"
        if not isinstance(row, dict):
            raise ListedInvalid(f"{where}：不是对象")
        missing = [k for k in REQUIRED if k not in row]
        if missing:
            raise ListedInvalid(f"{where}：缺键 {','.join(missing)}")
        if not str(row["name_cn"] or "").strip():
            raise ListedInvalid(f"{where}：name_cn 是空的（集团的键）")
        if not isinstance(row["aliases"], list) or not isinstance(row["subsidiaries"], list):
            raise ListedInvalid(f"{where}：aliases、subsidiaries 要是列表")
        if row["exchange"] not in EXCHANGES:
            raise ListedInvalid(f"{where}：exchange {row['exchange']!r} 不认识")
        if not re.fullmatch(CODE_PATTERN[row["exchange"]], str(row["code"])):
            raise ListedInvalid(f"{where}：code {row['code']!r} 位数或写法不对（{row['exchange']}）")
        if row["category"] not in CATEGORIES:
            raise ListedInvalid(f"{where}：category {row['category']!r} 不在 {'、'.join(CATEGORIES)} 里")
        if row["source"] not in SOURCES:
            raise ListedInvalid(f"{where}：source {row['source']!r} 不认识")
        if "active" in row and not isinstance(row["active"], bool):
            raise ListedInvalid(f"{where}：active 要是 true 或 false")
        if row.get("news_page") is not None:
            check_news_page(where, row["news_page"], row["name_cn"], news_seen)
        key = (row["exchange"], row["code"])
        if key in seen:
            raise ListedInvalid(f"{where}：{key} 重复")
        seen.add(key)
        if row["exchange"] in by_name.setdefault(row["name_cn"], set()):
            raise ListedInvalid(f"{where}：同一个 name_cn 在 {row['exchange']} 出现了两行")
        by_name[row["name_cn"]].add(row["exchange"])
    for market, codes in (data.get("builtin_categories") or {}).items():
        if market not in BUILTIN_KEYS:
            raise ListedInvalid(f"builtin_categories 的 {market!r} 不认识（HKEX、US）")
        for code, category in codes.items():
            if not re.fullmatch(BUILTIN_KEYS[market], code) or category not in CATEGORIES:
                raise ListedInvalid(f"builtin_categories {market} {code} {category}：写法不对")
    for market, codes in (data.get("builtin_category_unreviewed") or {}).items():
        known = (data.get("builtin_categories") or {}).get(market, {})
        if market not in BUILTIN_KEYS or any(c not in known for c in codes):
            raise ListedInvalid(f"builtin_category_unreviewed {market}：有不在 builtin_categories 里的代码")


def check_news_page(where: str, page, name_cn: str, seen: set) -> None:
    if not isinstance(page, dict):
        raise ListedInvalid(f"{where}：news_page 不是对象")
    if name_cn in seen:
        raise ListedInvalid(f"{where}：同一个 name_cn 的 news_page 只写一行")
    seen.add(name_cn)
    if not re.fullmatch(r"https?://\S+", str(page.get("url") or "")):
        raise ListedInvalid(f"{where}：news_page.url 要是 http(s) 网址")
    if page.get("mode") not in NEWS_MODES or page.get("detail_mode", "static") not in NEWS_MODES[:2]:
        raise ListedInvalid(f"{where}：news_page.mode 要是 {MODES_TEXT}，detail_mode 要是 static 或 browser")
    if page.get("body") not in NEWS_BODY:
        raise ListedInvalid(f"{where}：news_page.body 要是 {BODY_TEXT}")
    for key in ("skip", "note"):
        if key in page and not str(page[key] or "").strip():
            raise ListedInvalid(f"{where}：news_page.{key} 写了就要有内容（不读的写原因）")
    if set(page) - {"url", "mode", "detail_mode", "body", "skip", "note"}:
        raise ListedInvalid(f"{where}：news_page 有不认识的键")


def norms_of(row: dict) -> set[str]:
    names = [row.get("name_en"), row.get("name_cn"), *row.get("aliases", []),
             *(s.get("name_en") for s in row.get("subsidiaries", []))]
    return {objects.normalize_name(n, org=True) for n in names if n}


def match(rows: list[dict], object_ids: set[str], sponsors: dict[str, str]) -> tuple[list[dict], list[dict]]:
    """每行对上的机构对象和普查盘申办方名。object_ids：atlas_objects 里 org 对象编号；sponsors：{name_norm: 原名}。
    不同 name_cn 的两行认走同一个规范化名：这个名两边都不算，记进冲突（给人看，不猜）。返回 (每行结果, 冲突)。"""
    keys = [norms_of(r) for r in rows]
    owners: dict[str, set[str]] = {}
    for row, ks in zip(rows, keys):
        for k in ks:
            owners.setdefault(k, set()).add(row["name_cn"])
    conflicts = [{"name_norm": k, "name_cn": sorted(v)} for k, v in sorted(owners.items()) if len(v) > 1]
    clash = {c["name_norm"] for c in conflicts}
    out = []
    for row, ks in zip(rows, keys):
        ks = sorted(ks - clash)
        out.append({"org_object_ids": [f"org:registry_name:{k}" for k in ks if f"org:registry_name:{k}" in object_ids],
                    "matched_names": [sponsors[k] for k in ks if k in sponsors]})
    return out, conflicts


def read_census(engine) -> tuple[set[str], dict[str, str]]:
    """只读两条 SELECT（带 20 秒超时）：org 对象编号，申办方表 {name_norm: name}。"""
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = 20000"))
        ids = {r[0] for r in conn.execute(text("SELECT object_id FROM atlas_objects WHERE kind = 'org'"))}
        sponsors = {r[0]: r[1] for r in conn.execute(text("SELECT name_norm, name FROM atlas_sponsors"))}
    return ids, sponsors


def listed_pharma(engine=None, path: Path | None = None) -> dict:
    data = load(path)
    if engine is None:
        from db.session import get_engine

        engine = get_engine()
    ids, sponsors = read_census(engine)
    found, conflicts = match(data["orgs"], ids, sponsors)
    orgs = [{**row, "group": row["name_cn"], **m} for row, m in zip(data["orgs"], found)]
    hit = sum(bool(o["org_object_ids"] or o["matched_names"]) for o in orgs)
    return {"version": data["version"], "categories": list(CATEGORIES), "orgs": orgs,
            "builtin_categories": data.get("builtin_categories") or {},
            "builtin_category_unreviewed": data.get("builtin_category_unreviewed") or {},
            "category_note": CATEGORY_NOTE, "conflicts": conflicts,
            "summary": {"rows": len(orgs), "matched_rows": hit, "unmatched_rows": len(orgs) - hit}}


if __name__ == "__main__":
    # python -m core_engine.listed：只读报告——名单对上普查盘几家、哪些没对上、有没有争同一个名字的（给人补 aliases 用）
    out = listed_pharma()
    print(json.dumps({"version": out["version"], "summary": out["summary"], "conflicts": out["conflicts"],
                      "unmatched": [f"{o['exchange']} {o['code']} {o['name_cn']}" for o in out["orgs"]
                                    if not (o["org_object_ids"] or o["matched_names"])]}, ensure_ascii=False, indent=1))
