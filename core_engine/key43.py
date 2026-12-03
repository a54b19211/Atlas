"""43 家重点企业的标（待判列表每条带“是否 43 家重点企业”）。只读：读名单文件、只读查受理表和监管名单的申请人。

名单原文：/data/reference/cninfo-lists/key43.txt（序号,企业名称,层级），路径可用环境变量 ATLAS_KEY43_FILE 改。
别名：ontology/key43_aliases.json，按名单写法一家一条：legal（官方原件上的法人全称，和名单写法不同时才写）、verified（已核的别名）、
candidate（等主人确认的写法）。没写 legal 的，名单写法就是法人全称（43 家里 39 家如此，12-03 看原件页图核过）。
怎么算：
  事实：法人全称或已核的别名一字不差（含括号全半角）出现在申请人原文里、或就是对象名；
  候选：要经过规范化（全角半角、空格）才对上，或只对上候选写法（含和法人全称不同的名单写法）。
药（同药、认药、是不是药名）按“受理表、监管名单里写到这个药的那几条”的申请人算；公司按对象名算；英文申办方不算（只是线索）。"""
import json
import os
import unicodedata
from pathlib import Path

from sqlalchemy import text

LIST_FILE = Path(os.environ.get("ATLAS_KEY43_FILE", "/data/reference/cninfo-lists/key43.txt"))
ALIAS_FILE = Path(__file__).resolve().parents[1] / "ontology" / "key43_aliases.json"
FACT, CAND = "事实", "候选"


def norm(name: str | None) -> str:
    """规范化：全角转半角（括号）、去空白。"""
    return "".join(unicodedata.normalize("NFKC", name or "").split())


def _brackets(name: str) -> set[str]:
    """同一个名字的全角括号、半角括号两种写法（库里两种都有）。"""
    return {name, name.replace("(", "（").replace(")", "）"), name.replace("（", "(").replace("）", ")")}


def load(list_file: Path | None = None, alias_file: Path | None = None) -> list[dict]:
    """[{no, name, level, facts:[算事实的写法], candidate:[算候选的写法]}]；名单读不到返回空清单（不打标，不报错）。"""
    try:
        lines = (list_file or LIST_FILE).read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return []
    try:
        aliases = json.loads((alias_file or ALIAS_FILE).read_text(encoding="utf-8")).get("companies", {})
    except (OSError, ValueError):
        aliases = {}
    out = []
    for line in lines[1:]:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 3 and parts[1]:
            a = aliases.get(parts[1], {})
            legal = a.get("legal") or []
            out.append({"no": parts[0], "name": parts[1], "level": parts[2], "facts": [*(legal or [parts[1]]), *a.get("verified", [])],
                        "candidate": [*a.get("candidate", []), *([parts[1]] if legal else [])]})
    return out


def lookup(companies: list[dict]) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, str]]]:
    """(exact, normed)：exact 是一字不差的写法 → (名单全称, 事实/候选)；normed 是规范化以后的写法 → (名单全称, 候选)。纯函数。"""
    exact: dict[str, tuple[str, str]] = {}
    normed: dict[str, tuple[str, str]] = {}
    for c in companies:
        for n in c["facts"]:
            exact[n] = (c["name"], FACT)
        for n in c["candidate"]:
            exact.setdefault(n, (c["name"], CAND))
        for n in [*c["facts"], *c["candidate"]]:
            normed.setdefault(norm(n), (c["name"], CAND))
    return exact, normed


def match(name: str | None, exact: dict, normed: dict) -> tuple[str, str] | None:
    """一个写法对上哪家、事实还是候选；对不上 None。纯函数。"""
    if not name:
        return None
    return exact.get(name) or normed.get(norm(name))


def better(a: dict | None, b: dict | None) -> dict | None:
    if not a:
        return b
    if not b:
        return a
    return a if (a["level"] == FACT or b["level"] != FACT) else b


def strings(companies: list[dict]) -> list[str]:
    """查库用的全部写法（全角半角括号两种都列上），库里只做等值比较。"""
    out: set[str] = set()
    for c in companies:
        for n in [*c["facts"], *c["candidate"]]:
            out |= _brackets(n)
    return sorted(out)


def drug_hits(conn, companies: list[dict]) -> dict[str, dict]:
    """药对象 → 最好的一条标：受理表（app.companies）、监管名单（reg.applicant）的申请人对上 43 家，再经 app.drug / reg.drug 连到药。只读。"""
    if not companies:
        return {}
    exact, normed = lookup(companies)
    rows = conn.execute(text(
        "WITH a AS (SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE predicate = 'app.companies' ORDER BY subject_id, claim_id DESC), "
        "r AS (SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE predicate = 'reg.applicant' ORDER BY subject_id, claim_id DESC), "
        "hit AS (SELECT a.subject_id, c AS name, '受理表申请人' AS via FROM a, jsonb_array_elements_text(a.value) c "
        "        WHERE jsonb_typeof(a.value) = 'array' AND c = ANY(:n) "
        "        UNION ALL SELECT r.subject_id, r.value #>> '{}', '监管名单申请人' FROM r WHERE jsonb_typeof(r.value) = 'string' AND r.value #>> '{}' = ANY(:n)) "
        "SELECT DISTINCT d.value->>'object_id' AS drug, hit.name, hit.via FROM hit JOIN atlas_claims d ON d.subject_id = hit.subject_id "
        "AND d.predicate IN ('app.drug', 'reg.drug') WHERE d.value->>'object_id' IS NOT NULL"), {"n": strings(companies)}).all()
    out: dict[str, dict] = {}
    for drug, name, via in rows:
        m = match(name, exact, normed)
        if m:
            out[drug] = better(out.get(drug), {"tag": "key43", "company": m[0], "level": m[1], "via": via, "written": name})
    return out


def tag_rows(rows: list[dict], drugs: dict[str, dict], companies: list[dict]) -> None:
    """给每条待判打 priority_tags（就地改）：公司按对象名（另一边也看）；药按 drug_hits。纯函数（drugs 由 drug_hits 先查好）。"""
    exact, normed = lookup(companies)
    for r in rows:
        best = None
        for side in (r.get("object"), r.get("other")):
            if not side:
                continue
            oid = side.get("id") or ""
            if oid.startswith("org:"):
                m = match(side.get("name"), exact, normed)
                if m:
                    best = better(best, {"tag": "key43", "company": m[0], "level": m[1], "via": "对象名", "written": side.get("name")})
            elif oid.startswith("drug:"):
                best = better(best, drugs.get(oid))
        r["priority_tags"] = [best] if best else []
