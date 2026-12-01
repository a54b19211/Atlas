"""产品的上市药企名单表（制表符分隔 TSV）→ ontology/listed_pharma.json（M46）。

  python -m core_engine.listed_table 表.tsv [--out ontology/listed_pharma.json] [--version l1.20261202.1]

只改文件里的 version 和 orgs（行上人加的 news_page 按交易所+代码带过去）；builtin_categories（原来在采的 183 家港股、35 个美股的类别，人写）和未核名单保留。
同一个 (交易所, 代码) 出现两行：先报冲突、不写文件、退出码 3，不静默去重；产品定了以后删掉多的行，或临时加 --keep-first
（留先出现的那行，冲突照样报）。
--review 复核表.tsv：两栏，代码（code、代码）和类别（category、类别、复核后类别），可有交易所栏；用复核后的类别，并把这家的"未核"标注去掉。
类别没人核过的（表里没写 category 栏的行、builtin_categories 里没复核的）带标注"按名称初分，未核"。
表里的约定：`-`、`（程序补）`、空 = 没有；subsidiaries 写成 `中文名|英文名；中文名|英文名`；sponsor_names 用 `；` 分隔、
带 `[试验数]` 后缀。没有 code 的行、交易所认不出的行不写进文件，在报告里列出（缺什么），拿到代码以后再转。
表可以有 category 栏（药企、器械…，没有就是药企）和 active 栏（否、false、0、退市、不再采 = 不再采）。
不发任何请求。报告打到标准错误，文件写到 --out。
"""
import argparse
import csv
import json
import re
import sys
from datetime import date
from pathlib import Path

from core_engine import listed

BLANK = {"", "-", "（程序补）", "(程序补)"}
INACTIVE = {"否", "false", "0", "退市", "不再采", "n", "no"}


def cell(row: dict, key: str) -> str:
    return (row.get(key) or "").strip()


def real(value: str) -> str:
    return "" if value in BLANK else value


def split_list(value: str) -> list[str]:
    return [x.strip() for x in re.split(r"[；;]", value) if x.strip()]


def strip_marks(name: str) -> str:
    """去掉 `[370]` 试验数后缀和（H 股）之类括号。"""
    return re.sub(r"\s*[（(][^）)]*[）)]\s*$", "", re.sub(r"\s*\[\d+\]\s*$", "", name)).strip()


def subsidiaries(value: str) -> list[dict]:
    out = []
    for item in split_list(real(value)):
        cn, _, en = item.partition("|")
        out.append({"name_cn": cn.strip(), "name_en": en.strip()})
    return out


def exchange_of(row: dict) -> str:
    ex = cell(row, "exchange").upper()
    return ex if ex in listed.EXCHANGES else ""


def code_of(ex: str, code: str) -> str:
    code = code.strip().upper()
    if ex == "HKEX" and code.isdigit():
        return code.zfill(5)
    return code


def convert_row(row: dict) -> tuple[dict | None, str]:
    """(名单行, 不转的原因)。"""
    ex, code = exchange_of(row), real(cell(row, "code"))
    if not code:
        return None, "没有代码"
    if not ex:
        return None, f"交易所认不出（{cell(row, 'exchange') or '空'}）"
    code = code_of(ex, code)
    short = strip_marks(cell(row, "识别名"))
    name_cn, name_en = cell(row, "name_cn"), cell(row, "name_en")
    note = f"{cell(row, 'batch')} {cell(row, '出处')}".strip()
    if not name_cn:
        name_cn, note = short, note + "｜name_cn 暂用识别名，待核"
    if not name_cn:
        return None, "没有名字"
    aliases = []
    for a in [*split_list(real(cell(row, "aliases"))), short, *(strip_marks(s) for s in split_list(cell(row, "sponsor_names")))]:
        if a and a not in aliases and a not in (name_cn, name_en):
            aliases.append(a)
    stock_id = real(cell(row, "hkex_stock_id"))
    explicit = cell(row, "category")
    out = {"name_cn": name_cn, "name_en": name_en, "aliases": aliases, "exchange": ex, "code": code,
           "category": explicit or "药企",
           "cik": real(cell(row, "cik")) or None,
           "hkex_stock_id": int(stock_id) if stock_id.isdigit() else None,
           "cninfo_org_id": real(cell(row, "cninfo_org_id")) or None,
           "subsidiaries": subsidiaries(cell(row, "subsidiaries")),
           "source": "product_table", "source_note": note}
    if not explicit:
        out["category_note"] = listed.CATEGORY_NOTE
    if cell(row, "active").lower() in INACTIVE:
        out["active"] = False
    # M32 的栏：原样放行，不验
    place = {k: real(cell(row, c)) for k, c in (("province", "place_province"), ("city", "place_city"),
                                                  ("kind", "place_kind"), ("doc", "place_doc"))}
    if any(place.values()):
        out["place_raw"] = place
    for key in ("china_relation", "uscc"):
        if real(cell(row, key)):
            out[key] = real(cell(row, key))
    return out, ""


def convert(rows: list[dict]) -> tuple[list[dict], list[tuple[str, str]]]:
    orgs, skipped = [], []
    for row in rows:
        out, why = convert_row(row)
        if out:
            orgs.append(out)
        else:
            skipped.append((f"{cell(row, 'row')} {cell(row, '识别名') or cell(row, 'name_cn')}", why))
    return orgs, skipped


def find_conflicts(orgs: list[dict]) -> dict[tuple[str, str], list[str]]:
    """同一个 (交易所, 代码) 的多行：{键: [各行的 name_cn 和来源批次]}。"""
    seen: dict[tuple[str, str], list[dict]] = {}
    for o in orgs:
        seen.setdefault((o["exchange"], o["code"]), []).append(o)
    return {k: [f"{o['name_cn']}（{o['source_note'][:12]}）" for o in v] for k, v in seen.items() if len(v) > 1}


def read_review(path: str) -> dict[tuple[str, str], str]:
    """复核表 → {(HKEX 或 US, 代码): 类别}。认不出代码列、类别列，或类别不在类别表里就报错。"""
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh, delimiter="	"))
    head = list(rows[0]) if rows else []
    code_col = next((h for h in head if h.strip() in ("code", "代码", "股票代码")), None)
    cat_col = next((h for h in head if h.strip() in ("category", "类别", "复核后类别", "复核类别")), None)
    if not code_col or not cat_col:
        raise SystemExit(f"复核表认不出代码列或类别列：{head}")
    out = {}
    for r in rows:
        code, cat = r[code_col].strip().upper(), (r[cat_col] or "").strip()
        if not code or not cat:
            continue
        if cat not in listed.CATEGORIES:
            raise SystemExit(f"复核表 {code} 的类别 {cat!r} 不在 {'、'.join(listed.CATEGORIES)} 里")
        out[("HKEX", code.zfill(5)) if code.isdigit() else ("US", code)] = cat
    return out


def apply_review(data: dict, review: dict) -> list[str]:
    """复核后的类别写进 builtin_categories 和名单行，去掉这些家的"未核"。返回复核表里在名单里找不到的代码。"""
    cats, unreviewed = data["builtin_categories"], data["builtin_category_unreviewed"]
    ex = {"HKEX": ("HKEX",), "US": ("NASDAQ", "NYSE", "OTC")}
    unknown = []
    for (market, code), cat in review.items():
        hit = False
        if code in cats.get(market, {}):
            cats[market][code], hit = cat, True
            unreviewed[market] = [c for c in unreviewed.get(market, []) if c != code]
        for o in data["orgs"]:
            if o["exchange"] in ex[market] and o["code"] == code:
                o["category"], hit = cat, True
                o.pop("category_note", None)
        if not hit:
            unknown.append(code)
    return unknown


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("table")
    parser.add_argument("--out", default=str(listed.LISTED_FILE))
    parser.add_argument("--review", help="类别复核表（TSV）")
    parser.add_argument("--keep-first", action="store_true", help="同代码两行：留先出现的，冲突照样报")
    parser.add_argument("--version", default=f"l1.{date.today():%Y%m%d}.1")
    args = parser.parse_args(argv)
    with open(args.table, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh, delimiter="\t"))
    orgs, skipped = convert(rows)
    conflicts = find_conflicts(orgs)
    for key, who in conflicts.items():
        print(f"  冲突：{key[0]} {key[1]} 有 {len(who)} 行：{'；'.join(who)}", file=sys.stderr)
    if conflicts and not args.keep_first:
        print(f"同代码冲突 {len(conflicts)} 个，没写文件（产品定了删多的行，或临时加 --keep-first）", file=sys.stderr)
        return 3
    if conflicts:
        seen = set()
        orgs = [o for o in orgs if not ((o["exchange"], o["code"]) in seen or seen.add((o["exchange"], o["code"])))]
    out = Path(args.out)
    old = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    news = {(o["exchange"], o["code"]): o["news_page"] for o in old.get("orgs", []) if o.get("news_page")}  # M64：人加的新闻栏目，表里没有，原样带过
    for o in orgs:
        if (o["exchange"], o["code"]) in news:
            o["news_page"] = news[(o["exchange"], o["code"])]
    keep = old.get("builtin_categories", {})
    unreviewed = old.get("builtin_category_unreviewed") or {m: sorted(c) for m, c in keep.items()}
    data = {"version": args.version, "description": "上市药企名单：人写，不用模型猜", "orgs": orgs, "builtin_categories": keep,
            "builtin_category_unreviewed": unreviewed}
    unknown = apply_review(data, read_review(args.review)) if args.review else []
    listed.validate(data)  # 不合格就不写文件
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"表 {len(rows)} 行 → 名单 {len(orgs)} 行，未转 {len(skipped)} 行，同代码冲突 {len(conflicts)} 个", file=sys.stderr)
    if unknown:
        print(f"  复核表里这些代码在名单里找不到：{'、'.join(unknown)}", file=sys.stderr)
    for who, why in skipped:
        print(f"  未转：{who}：{why}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
