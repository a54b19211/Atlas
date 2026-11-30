"""
赛道文件和测量表（M14）：对一条赛道，从最近一份 ok 的普查快照算按季度的新登记序列，每个数带成员清单（算账单）。

  compute [--as-of 日期]   读 ontology/tracks.json 和最近一份 ok 快照，算全部赛道，一个事务写 atlas_measures。
表在 V038。只读快照和申办方表；不写 fabric、不建对象、不联网。
"中国申办方"的判法只有一处：census.is_china_sponsor（M7-R5）。
"""
import json
import re
import sys
import time
from datetime import date, timedelta, timezone
from pathlib import Path

from sqlalchemy import text

from core_engine import census
from core_engine.objects import clean_generic_name, find_dev_codes, normalize_name

TRACKS_FILE = Path(__file__).resolve().parents[1] / "ontology" / "tracks.json"
CENSUS_ID = "cn_drug_trials"
FIRST_PERIOD = "2020Q1"
MEASURES = ("trials", "sponsors", "sponsors_industry", "sponsors_other", "industry_involved", "products",
            "jiangsu_site_trials", "share")
# 赛道成员写法（M14-R1）。M25、M19 加新键时只往这两张表里加：MEMBER_KEYS 是认得的键，MEMBER_ALIASES 是别名（别名 -> 正名）。
MEMBER_KEYS = ("intr_keywords_any", "cond_mesh_any", "cond_keywords_any")
MEMBER_ALIASES: dict[str, str] = {}
BJ = timezone(timedelta(hours=8))
PERIOD_RE = re.compile(r"^(\d{4})Q([1-4])$")
INSERT_BATCH = 500


class TracksFileError(ValueError):
    pass


# ── 季度 ──────────────────────────────────────────────────────────────
def period_of(d: date) -> str:
    return f"{d.year}Q{(d.month - 1) // 3 + 1}"


def period_index(period: str) -> int:
    m = PERIOD_RE.match(period)
    if not m:
        raise ValueError(f"bad period: {period}")
    return int(m.group(1)) * 4 + int(m.group(2)) - 1


def period_name(index: int) -> str:
    return f"{index // 4}Q{index % 4 + 1}"


def last_ended_period(ref: date) -> str:
    """最近一个已结束的季度：季度最后一天早于 ref。ref 所在的季度没过完，所以是它的前一个。"""
    return period_name(period_index(period_of(ref)) - 1)


def periods_between(first: str, last: str) -> list[str]:
    return [period_name(i) for i in range(period_index(first), period_index(last) + 1)]


# ── 赛道文件（R1、R2）────────────────────────────────────────────────────
def load_tracks(path: Path = TRACKS_FILE) -> dict:
    """读 tracks.json 并检查；返回 {version, tracks:[...]}，关键词已转小写、MeSH 号已转大写。"""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    if not doc.get("version") or not isinstance(doc.get("tracks"), list) or not doc["tracks"]:
        raise TracksFileError("文件要有 version 和 tracks 列表")
    seen, controls, tracks = set(), 0, []
    for t in doc["tracks"]:
        for key in ("id", "name", "why", "version", "member"):
            if key not in t or (key != "member" and not t[key]):
                raise TracksFileError(f"赛道缺 {key}：{t.get('id')}")
        if t["id"] in seen:
            raise TracksFileError(f"赛道 id 重复：{t['id']}")
        seen.add(t["id"])
        if t.get("role") not in (None, "control"):
            raise TracksFileError(f"role 只认 control：{t['id']}")
        controls += t.get("role") == "control"
        member = {}
        for key, value in t["member"].items():
            name = MEMBER_ALIASES.get(key, key)
            if name not in MEMBER_KEYS:
                raise TracksFileError(f"不认得的成员键 {key}：{t['id']}")
            if not isinstance(value, list) or not value or not all(isinstance(x, str) and x.strip() for x in value):
                raise TracksFileError(f"{key} 要是非空的字符串列表：{t['id']}")
            member[name] = [x.strip().upper() for x in value] if name == "cond_mesh_any" else [x.strip().lower() for x in value]
        tracks.append({**t, "member": member})
    if controls != 1:
        raise TracksFileError("文件里要有且只有一条 role 为 control 的赛道")
    return {"version": doc["version"], "tracks": tracks}


# ── 判成员（R1，纯函数）────────────────────────────────────────────────────
def kw_hit(haystack: str, keywords: list[str]) -> bool:
    """整词匹配：关键词前后不能紧挨字母、数字（下划线也算词字符，和 SQL 的 \\m \\M 一致）。haystack 已转小写。"""
    return any(re.search(r"(?<!\w)" + re.escape(k) + r"(?!\w)", haystack) for k in keywords)


def is_member(row: dict, member: dict) -> bool:
    if "intr_keywords_any" in member:
        intr_text = (row["title"] or "").lower() + " | " + " | ".join(str(x) for x in row["interventions"] or []).lower()
        if not kw_hit(intr_text, member["intr_keywords_any"]):
            return False
    mesh_keys, kw_keys = member.get("cond_mesh_any"), member.get("cond_keywords_any")
    if mesh_keys is None and kw_keys is None:
        return True
    mesh_ok = bool(mesh_keys) and bool((set(row["mesh_ids"] or []) | set(row["mesh_ancestors"] or [])) & set(mesh_keys))
    kw_ok = bool(kw_keys) and kw_hit(" | ".join(str(x) for x in row["conditions"] or []).lower(), kw_keys)
    return mesh_ok or kw_ok


# ── 算量（R3、R4，纯函数）────────────────────────────────────────────────────
def product_keys(name: str) -> set:
    """试验组药名的键：含 placebo 的不要；有研发代号按代号，没有按去尾词后的规范名（M10 的函数）。"""
    if "placebo" in (name or "").lower():
        return set()
    codes = find_dev_codes(name)
    if codes:
        return {("code", c) for c, _ in codes}
    generic = clean_generic_name(name)
    return {("name", generic)} if generic else set()


def quarter_measures(rows: list[dict], sponsor_class: dict[str, str | None]) -> dict:
    """一条赛道一个季度的成员 -> 7 个量（share 另算）和登记号清单。sponsor_class：申办方规范名 -> 申办方表里的类别。"""
    names = {r["lead_sponsor_norm"] for r in rows}
    industry = {n for n in names if sponsor_class.get(n) == "INDUSTRY"}
    involved = set(industry)
    products = set()
    for r in rows:
        for c in r["collaborators"] or []:
            if (c or {}).get("class") == "INDUSTRY" and (c or {}).get("name"):
                involved.add(normalize_name(c["name"], org=True))
        for d in r["arm_drugs"] or []:
            products |= product_keys(d)
    return {
        "trials": len(rows), "sponsors": len(names), "sponsors_industry": len(industry),
        "sponsors_other": len(names) - len(industry), "industry_involved": len(involved), "products": len(products),
        "jiangsu_site_trials": sum(any("jiangsu" in str(s).lower() for s in r["cn_states"] or []) for r in rows),
        "members": sorted(r["nct"] for r in rows),
    }


def build_measures(members: list[dict], sponsors: dict[str, dict], tracks: list[dict], last_period: str) -> dict:
    """返回 {track_id: {period: {量: 值, "members": [...]}}}，2020Q1 到 last_period 每季都有（没成员的为 0）。
    members：快照成员行；sponsors：申办方规范名 -> 申办方表那一行。不在申办方表里的、不是中国申办方的都不数。"""
    periods = periods_between(FIRST_PERIOD, last_period)
    china = {n: census.is_china_sponsor(s["country"], s["needs_review"], s["reviewed_country"]) for n, s in sponsors.items()}
    sponsor_class = {n: s["lead_class"] for n, s in sponsors.items()}
    pool = {p: [] for p in periods}
    for r in members:
        if r["first_posted"] is None or not china.get(r["lead_sponsor_norm"]):
            continue
        p = period_of(r["first_posted"])
        if p in pool:
            pool[p].append(r)
    out = {}
    for t in tracks:
        out[t["id"]] = {p: quarter_measures([r for r in pool[p] if is_member(r, t["member"])], sponsor_class) for p in periods}
    control = next(t["id"] for t in tracks if t.get("role") == "control")
    for t in tracks:
        for p in periods:
            denom = out[control][p]["trials"]
            out[t["id"]][p]["share"] = round(out[t["id"]][p]["trials"] / denom, 4) if denom else 0
    return out


# ── 读库、写库 ────────────────────────────────────────────────────────────
MEMBER_SQL = ("SELECT nct, title, first_posted, lead_sponsor, lead_sponsor_norm, lead_class, collaborators, conditions, "
              "mesh_ids, mesh_ancestors, interventions, arm_drugs, cn_states FROM atlas_census_members WHERE pull_id = :p")


def _write(engine, tracks: list[dict], built: dict, pull_id: int) -> int:
    rows = []
    for t in tracks:
        for p, vals in built[t["id"]].items():
            for m in MEASURES:
                rows.append({"track_id": t["id"], "track_version": t["version"], "measure": m, "period": p, "pull_id": pull_id,
                             "value": vals[m], "members": json.dumps(vals["members"]) if m == "trials" else None})
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM atlas_measures WHERE pull_id = :p AND track_id = ANY(:ids)"),
                     {"p": pull_id, "ids": [t["id"] for t in tracks]})
        for i in range(0, len(rows), INSERT_BATCH):
            conn.execute(text("INSERT INTO atlas_measures (track_id, track_version, measure, period, pull_id, value, members) "
                              "VALUES (:track_id, :track_version, :measure, :period, :pull_id, :value, CAST(:members AS jsonb))"),
                         rows[i:i + INSERT_BATCH])
    return len(rows)


def compute(engine=None, path: Path = TRACKS_FILE, as_of: date | None = None, census_id: str = CENSUS_ID) -> dict:
    """算全部赛道并写表。没有 ok 的快照抛 LookupError。"""
    from db.session import get_engine

    started = time.time()
    engine = engine or get_engine()
    cfg = load_tracks(path)
    with engine.connect() as conn:
        pull = conn.execute(text("SELECT pull_id, finished_at FROM atlas_census_pulls WHERE census_id = :c AND ok "
                                 "ORDER BY finished_at DESC, pull_id DESC LIMIT 1"), {"c": census_id}).mappings().first()
        if pull is None:
            raise LookupError("no_ok_pull")
        members = [dict(r) for r in conn.execute(text(MEMBER_SQL), {"p": pull["pull_id"]}).mappings()]
        sponsors = {r["name_norm"]: dict(r) for r in conn.execute(text(
            "SELECT name_norm, lead_class, country, needs_review, reviewed_country FROM atlas_sponsors")).mappings()}
    ref = as_of or pull["finished_at"].astimezone(BJ).date()  # "已结束"以快照取数日为准
    last = last_ended_period(ref)
    built = build_measures(members, sponsors, cfg["tracks"], last)
    n = _write(engine, cfg["tracks"], built, pull["pull_id"])
    return {"pull_id": pull["pull_id"], "tracks": len(cfg["tracks"]), "periods": len(periods_between(FIRST_PERIOD, last)),
            "first_period": FIRST_PERIOD, "last_period": last, "rows": n,
            "no_sponsor_row": len({r["lead_sponsor_norm"] for r in members} - set(sponsors)),
            "seconds": round(time.time() - started, 1)}


# ── 读（接口用）──────────────────────────────────────────────────────────
def _latest_pull(conn, track_id: str) -> int | None:
    return conn.execute(text("SELECT max(pull_id) FROM atlas_measures WHERE track_id = :t"), {"t": track_id}).scalar()


def _number(measure: str, value):
    return float(value) if measure == "share" else int(value)


def list_tracks(engine=None, path: Path = TRACKS_FILE) -> list[dict]:
    from db.session import get_engine

    cfg = load_tracks(path)
    out = []
    with (engine or get_engine()).connect() as conn:
        for t in cfg["tracks"]:
            pull = _latest_pull(conn, t["id"])
            last = conn.execute(text("SELECT max(period) FROM atlas_measures WHERE track_id = :t AND pull_id = :p"),
                                {"t": t["id"], "p": pull}).scalar() if pull is not None else None
            out.append({"id": t["id"], "name": t["name"], "why": t["why"], "version": t["version"],
                        "role": t.get("role"), "pull_id": pull, "last_period": last})
    return out


def series(track_id: str, measure: str, start: str = FIRST_PERIOD, engine=None) -> dict | None:
    """最近一份快照的序列；还没算过返回 None。"""
    from db.session import get_engine

    with (engine or get_engine()).connect() as conn:
        pull = _latest_pull(conn, track_id)
        if pull is None:
            return None
        rows = conn.execute(text("SELECT period, value, track_version FROM atlas_measures WHERE track_id = :t AND pull_id = :p "
                                 "AND measure = :m ORDER BY period"), {"t": track_id, "p": pull, "m": measure}).mappings().all()
    return {"track_id": track_id, "track_version": rows[0]["track_version"] if rows else None, "pull_id": pull, "measure": measure,
            "points": [{"period": r["period"], "value": _number(measure, r["value"])} for r in rows
                       if period_index(r["period"]) >= period_index(start)]}


def members_of(track_id: str, period: str, engine=None) -> dict | None:
    from db.session import get_engine

    with (engine or get_engine()).connect() as conn:
        pull = _latest_pull(conn, track_id)
        if pull is None:
            return None
        ncts = conn.execute(text("SELECT members FROM atlas_measures WHERE track_id = :t AND pull_id = :p AND measure = 'trials' "
                                 "AND period = :q"), {"t": track_id, "p": pull, "q": period}).scalar() or []
        rows = conn.execute(text("SELECT nct, first_posted, lead_sponsor, lead_class, arm_drugs FROM atlas_census_members "
                                 "WHERE pull_id = :p AND nct = ANY(:n) ORDER BY first_posted, nct"), {"p": pull, "n": list(ncts)}).mappings().all()
    return {"track_id": track_id, "period": period, "pull_id": pull,
            "members": [{"nct": r["nct"], "first_posted": r["first_posted"].isoformat() if r["first_posted"] else None,
                         "lead_sponsor": r["lead_sponsor"], "lead_class": r["lead_class"], "arm_drugs": r["arm_drugs"]} for r in rows]}


def main(argv=None) -> int:
    """python -m core_engine.measures compute [--as-of 日期]（经 scripts/atlas.sh run）。最后一行是 JSON。"""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m core_engine.measures")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("compute", help="算全部赛道并写 atlas_measures").add_argument("--as-of", help="已结束季度的基准日，缺省为快照取数日")
    args = parser.parse_args(argv)
    try:
        as_of = date.fromisoformat(args.as_of) if args.as_of else None
    except ValueError:
        print(json.dumps({"error": "bad_as_of"}))
        return 2
    try:
        result = compute(as_of=as_of)
    except TracksFileError as e:
        print(json.dumps({"error": "tracks_file", "detail": str(e)}, ensure_ascii=False))
        return 2
    except LookupError:
        print(json.dumps({"error": "no_ok_pull"}))
        return 1
    except Exception as e:  # 不带连接串，只打印错误类型
        print(json.dumps({"error": "compute_failed", "kind": type(e).__name__}))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
