"""产品的上市药企名单表（制表符分隔 TSV）→ ontology/listed_pharma.json（M46）。

  python -m core_engine.listed_table 表.tsv [--out ontology/listed_pharma.json] [--version l1.20261202.1]

只改文件里的 version 和 orgs；builtin_categories（原来在采的 183 家港股、35 个美股的类别，人写）原样保留。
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
    out = {"name_cn": name_cn, "name_en": name_en, "aliases": aliases, "exchange": ex, "code": code,
           "category": cell(row, "category") or "药企",
           "cik": real(cell(row, "cik")) or None,
           "hkex_stock_id": int(stock_id) if stock_id.isdigit() else None,
           "cninfo_org_id": real(cell(row, "cninfo_org_id")) or None,
           "subsidiaries": subsidiaries(cell(row, "subsidiaries")),
           "source": "product_table", "source_note": note}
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


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("table")
    parser.add_argument("--out", default=str(listed.LISTED_FILE))
    parser.add_argument("--version", default=f"l1.{date.today():%Y%m%d}.1")
    args = parser.parse_args(argv)
    with open(args.table, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh, delimiter="\t"))
    orgs, skipped = convert(rows)
    out = Path(args.out)
    keep = json.loads(out.read_text(encoding="utf-8")).get("builtin_categories", {}) if out.exists() else {}
    data = {"version": args.version, "description": "上市药企名单：人写，不用模型猜", "orgs": orgs, "builtin_categories": keep}
    listed.validate(data)  # 不合格就不写文件
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"表 {len(rows)} 行 → 名单 {len(orgs)} 行，未转 {len(skipped)} 行", file=sys.stderr)
    for who, why in skipped:
        print(f"  未转：{who}：{why}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
