"""
图的固定查询（M54-R8）和临场查询（R10）。**只读**：所有查询都走驱动的只读事务（`execute_read`），图服务本身也是只读库；
这里没有任何往图里写的语句（core_engine.graph_build audit 查这一点）。雷达不连图，只经 api/routers/graph.py 的接口。

每个结果都带：
  graph        建图是哪份、哪天建的、骨架哪一版和许可
  not_connected  这类查询里哪些类别还没接入
每一行带 steps：一步一项，各自写 rel、来路 source_kind、出处 ref、日期 date（骨架线再带来源库名、网址）。
结构线（同名对）不算来路，不进计数，只用来把同一个药的两个骨架节点并成一个。
"""
import itertools
import json
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

from loguru import logger

from config.settings import APP
from core_engine import person_names, provenance
from core_engine.graph_build import load_rules, max_phase, phase_rank
from core_engine.objects import drug_key, normalize_name


class GraphUnavailable(Exception):
    """图还没建、还没切换，或图服务连不上。"""


class NotFound(Exception):
    pass


class Ambiguous(Exception):
    def __init__(self, candidates: list[dict]):
        super().__init__("对上不止一个")
        self.candidates = candidates


class NotReady(Exception):
    """等别的模块定口径（第 4 个查询等 M11）。"""


_driver = None


def get_driver():
    global _driver
    if _driver is None:
        if not APP.GRAPH_BOLT_URL:
            raise GraphUnavailable("GRAPH_BOLT_URL 没配")
        from neo4j import GraphDatabase

        _driver = GraphDatabase.driver(APP.GRAPH_BOLT_URL, auth=(APP.GRAPH_USER, APP.GRAPH_PASSWORD), connection_timeout=5,
                                      notifications_min_severity="OFF")
    return _driver


def read(cypher: str, params: dict | None = None, timeout: int = 30, max_rows: int = 200000) -> list[dict]:
    """只读事务里跑一条查询，最多取 max_rows 行。"""
    from neo4j import unit_of_work
    from neo4j.exceptions import ServiceUnavailable

    @unit_of_work(timeout=timeout)
    def work(tx):
        return [r.data() for r in itertools.islice(tx.run(cypher, params or {}), max_rows)]

    try:
        with get_driver().session(default_access_mode="READ") as session:
            return session.execute_read(work)
    except ServiceUnavailable as e:
        raise GraphUnavailable("图服务连不上（可能正在切换）") from e


def counts() -> dict:
    """运行中的图按标签的点数、按类型的线数（切换后核对、status 用）。"""
    nodes = {r["l"]: r["n"] for r in read("MATCH (n) RETURN labels(n)[0] AS l, count(*) AS n")}
    rels = {r["t"]: r["n"] for r in read("MATCH ()-[r]->() RETURN type(r) AS t, count(*) AS n")}
    return {"nodes": nodes, "rels": rels}


def graph_info(engine, build_id: int | None = None) -> dict:
    """响应里的 graph 一栏：建图是哪份、哪天、骨架哪一版。没有在用的图就报不可用。"""
    from sqlalchemy import text

    build_id = build_id or (APP.GRAPH_QUERY_BUILD or None)
    sql = "SELECT * FROM atlas_graph_builds WHERE " + ("build_id=:b" if build_id else "status='active'")
    with engine.connect() as conn:
        r = conn.execute(text(sql), {"b": build_id}).mappings().first()
    if not r:
        raise GraphUnavailable("还没有在用的图")
    return {"build_id": r["build_id"], "built_at": r["built_at"].isoformat(), "skeleton": r["skeleton_label"], "skeleton_license": r["skeleton_license"],
            "skeleton_version_id": r["skeleton_version_id"], "rules_version": r["rules_version"], "not_connected": r["not_connected"]}


def usable_target(step: dict | None) -> bool:
    """同靶点清单能用的靶点线：有出处（ref），来路不是"模型或规则判定"（旧图没有 tier 栏，按 source_kind 认 model）。"""
    s = step or {}
    return bool(s.get("ref")) and s.get("source_kind") != "model" and s.get("tier") != "模型或规则判定"


def _step(rel: str, d: dict | None, **extra) -> dict:
    d = {k: v for k, v in (d or {}).items() if v not in (None, "", [])}
    return {"rel": rel, **d, **extra}


def _wrap(info: dict, body: dict, relevant: list[str]) -> dict:
    nc = [n for n in info["not_connected"] if any(w in n["name"] for w in relevant)]
    return {"graph": {k: info[k] for k in ("build_id", "built_at", "skeleton", "skeleton_license")}, "not_connected": nc, **body}


def step_claim_ids(body) -> list[int]:
    """（纯函数）结果里每一步出处（带 rel 的小字典）的 ref 是 claim:<说法编号> 的，取出说法编号。"""
    out = []

    def walk(x):
        if isinstance(x, dict):
            ref = x.get("ref")
            if "rel" in x and isinstance(ref, str) and ref.startswith("claim:") and ref[6:].isdigit():
                out.append(int(ref[6:]))
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(body)
    return list(dict.fromkeys(out))


def stamp_steps(body, versions: dict) -> None:
    """（纯函数）每一步出处写上原件版本：说法在库里有版本号的给版本号，没有的（骨架、模型判的）写"版本未知"。"""
    if isinstance(body, dict):
        if "rel" in body and "ref" in body:
            ref = body.get("ref")
            cid = int(ref[6:]) if isinstance(ref, str) and ref.startswith("claim:") and ref[6:].isdigit() else None
            provenance.stamp(body, versions.get(cid))
        for v in body.values():
            stamp_steps(v, versions)
    elif isinstance(body, list):
        for v in body:
            stamp_steps(v, versions)


def attach_versions(engine, info: dict, body: dict, relevant: list[str]) -> dict:
    """_wrap 之后给每一步出处补原件版本（图里的线只存了说法编号，版本按说法编号回说法表取，一条 SELECT）。"""
    from sqlalchemy import text

    out = _wrap(info, body, relevant)
    ids = step_claim_ids(out)
    versions = {}
    if ids and engine is not None:  # 测试里假的图没有库：版本按"版本未知"计
        with engine.connect() as conn:
            conn.execute(text("SET LOCAL statement_timeout = '5s'"))
            versions = {r[0]: r[1] for r in conn.execute(text("SELECT claim_id, version_id FROM atlas_claims WHERE claim_id = ANY(:i)"), {"i": ids})}
    stamp_steps(out, versions)
    out["version_unknown"] = sum(1 for _ in _steps(out) if not _.get("version_id"))
    return out


def _steps(x):
    if isinstance(x, dict):
        if "rel" in x and "ref" in x:
            yield x
        for v in x.values():
            yield from _steps(v)
    elif isinstance(x, list):
        for v in x:
            yield from _steps(v)


# ── 认药、认机构 ──────────────────────────────────────────────────────
def resolve_drug(engine, info: dict, ref: str) -> list[dict]:
    """名字或 key → 图里的药点（骨架里同一个药的两个节点并成一个）。对上不止一个药返回 Ambiguous，没有返回 NotFound。
    返回这个药的全部节点 [{key, name}]。"""
    from sqlalchemy import text

    ref = ref.strip()
    cands = {r["key"] for r in read("MATCH (d:Drug) WHERE d.key = $r OR $r IN coalesce(d.object_ids, []) RETURN d.key AS key", {"r": ref})}
    if not cands:
        norm = normalize_name(ref)
        scheme, value = drug_key(ref)
        with engine.connect() as conn:
            ids = {r[0] for r in conn.execute(text(
                "SELECT a.node_id FROM atlas_skel_aliases a JOIN atlas_skel_nodes n USING (version_id, node_id) "
                "WHERE a.version_id=:v AND n.kind='drug' AND a.alias_norm=:n LIMIT 50"), {"v": info["skeleton_version_id"], "n": norm})}
            ids |= {r[0] for r in conn.execute(text("SELECT object_id FROM atlas_objects WHERE kind='drug' AND id_scheme=:s AND id_value=:v LIMIT 50"),
                                               {"s": scheme, "v": value})}
        if ids:
            cands = {r["key"] for r in read("MATCH (d:Drug) WHERE d.key IN $ks OR any(o IN coalesce(d.object_ids, []) WHERE o IN $ks) "
                                            "RETURN d.key AS key", {"ks": sorted(ids)})}
    if not cands:
        raise NotFound(f"图里没有这个药：{ref}")
    # 并上骨架里同一个药的另一个节点
    rows = read("MATCH (d:Drug) WHERE d.key IN $ks OPTIONAL MATCH (d)-[:SAME_DRUG_IN_SKELETON]-(x:Drug) "
                "RETURN d.key AS key, d.name AS name, collect(DISTINCT x.key) AS partners", {"ks": sorted(cands)})
    parent = {}

    def find(k):
        while parent.setdefault(k, k) != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for r in rows:
        for p in r["partners"]:
            parent[find(r["key"])] = find(p)
    groups = defaultdict(list)
    for r in rows:
        groups[find(r["key"])].append(r["key"])
    if len(groups) > 1:
        raise Ambiguous([{"key": r["key"], "name": r["name"]} for r in rows])
    keys = sorted({k for r in rows for k in [r["key"], *r["partners"]]})
    names = {r["key"]: r["name"] for r in read("MATCH (d:Drug) WHERE d.key IN $ks RETURN d.key AS key, d.name AS name", {"ks": keys})}
    return [{"key": k, "name": names.get(k)} for k in keys]


def resolve_org(ref: str) -> str:
    ref = ref.strip()
    key = ref if ref.startswith("org:") else f"org:registry_name:{normalize_name(ref, org=True)}"
    if not read("MATCH (o:Org {key: $k}) RETURN o.key AS key", {"k": key}):
        raise NotFound(f"图里没有这个机构：{ref}")
    return key


# ── 1. 同靶点还有谁 ───────────────────────────────────────────────────
def peers(engine, ref: str, limit: int = 200, trial_limit: int = 20, build_id: int | None = None) -> dict:
    rules = load_rules()
    order, src_order = rules["phase_order"], rules["source_order"]
    info = graph_info(engine, build_id)
    drug = resolve_drug(engine, info, ref)
    keys = [d["key"] for d in drug]
    fields = "{.source_kind, .tier, .ref, .date, .source_dbs, .source_urls, .relation, .source_name, .conflict, .multi_target}"
    # 同一个基因符号挂在几个节点上的（被药打的有 23 个），按符号合并；没有符号的（NCBI 基因号）按节点自己
    # 只用带出处、来路不是"模型或规则判定"的靶点线（设计《10》）：没有这样的线就是"靶点未知"，自己不出同行，也不出现在别人的同靶点清单里
    own, gene_keys = defaultdict(list), defaultdict(set)
    for r in read(f"MATCH (d:Drug)-[rt:TARGETS]->(g:Gene) WHERE d.key IN $ks RETURN g.key AS gene, g.symbol AS symbol, rt{fields} AS step",
                  {"ks": keys}):
        if usable_target(r["step"]):
            own[r["symbol"] or r["gene"]].append(_step("TARGETS", r["step"], gene_key=r["gene"]))
    rows = [r for r in read(f"MATCH (g:Gene)<-[rp:TARGETS]-(p:Drug) WHERE (g.symbol IN $symbols OR g.key IN $symbols) AND NOT p.key IN $ks "
                            f"RETURN g.key AS gene, coalesce(g.symbol, g.key) AS symbol, p.key AS peer, p.name AS name, p.origin AS origin, "
                            f"rp{fields} AS step", {"symbols": sorted(own), "ks": keys}) if usable_target(r["step"])] if own else []
    for r in rows:
        gene_keys[r["symbol"]].add(r["gene"])
    peer_keys = sorted({r["peer"] for r in rows})
    partners = {r["key"]: r["partners"] for r in read(
        "MATCH (p:Drug) WHERE p.key IN $ks OPTIONAL MATCH (p)-[:SAME_DRUG_IN_SKELETON]-(q:Drug) RETURN p.key AS key, collect(DISTINCT q.key) AS partners",
        {"ks": peer_keys})}
    parent = {}

    def find(k):
        while parent.setdefault(k, k) != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for k, ps in partners.items():
        for p in ps:
            parent[find(k)] = find(p)
    all_keys = sorted({*peer_keys, *[p for ps in partners.values() for p in ps]} - set(keys))
    trials = defaultdict(dict)  # 药点 key → {trial key → 行}
    for r in read(f"MATCH (t:Trial)-[tt:TESTS]->(d:Drug) WHERE d.key IN $ks OPTIONAL MATCH (t)-[ss:SPONSORED_BY]->(o:Org) "
                  f"RETURN d.key AS drug, t.key AS trial, t.nct AS nct, t.phases AS phases, t.status AS status, t.first_posted AS first_posted, "
                  f"tt{fields} AS tt, ss{fields} AS ss, o.name AS sponsor, o.key AS sponsor_key, o.country AS country, "
                  f"t.sponsor_class AS sponsor_class",
                  {"ks": all_keys}):
        trials[r["drug"]][r["trial"]] = r
    members = defaultdict(lambda: {"names": {}, "steps": [], "origin": None, "keys": set()})
    for r in rows:
        m = members[(r["symbol"], find(r["peer"]))]
        m["names"][r["peer"]] = r["name"]
        m["steps"].append({"node": r["peer"], **_step("TARGETS", r["step"])})
        m["origin"] = m["origin"] or r["origin"]
    out, model_n = [], 0
    for (symbol, comp), m in members.items():
        nodes = {k for k in {*m["names"], *itertools.chain.from_iterable(partners.get(k, []) for k in m["names"])} if find(k) == comp}
        seen = {}
        for k in sorted(nodes):
            for tk, tr in trials.get(k, {}).items():
                seen.setdefault(tk, tr)
        tl = sorted(seen.values(), key=lambda t: t["first_posted"] or "", reverse=True)
        phases = [p for t in tl for p in t["phases"] or []]
        sponsors = masked_sponsors(tl)  # 人的姓名不上页面；个人申办的各算一个，计数照算
        best = min((s["source_kind"] for s in m["steps"] if s.get("source_kind")), key=lambda x: src_order.index(x) if x in src_order else 99,
                   default=None)
        is_model = all(s.get("source_kind") == "model" for s in m["steps"])
        model_n += is_model
        out.append({"nature": "线索",  # 同靶点只是线索，不进卡面事实句（组员规矩：清单每行标事实或线索；设计《09》《10》）
                    "gene": symbol, "gene_keys": sorted(gene_keys[symbol]), "peer": sorted(m["names"].values(), key=lambda x: (x is None, x))[0], "peer_keys": sorted(nodes),
                    "origin": m["origin"], "max_phase": max_phase(phases, order), "phase_rank": phase_rank(phases, order),
                    "trial_count": len(tl), "sponsors": sponsors[:50], "best_source": best, "target_model_only": is_model,
                    "target_steps": m["steps"], "own_target_steps": own.get(symbol, []),
                    "trials": [{"nct": t["nct"], "phases": t["phases"], "status": t["status"], "first_posted": t["first_posted"],
                                "sponsor": person_names.shown(t["sponsor"], t.get("sponsor_class")), "steps": [_step("TESTS", t["tt"]), *([_step("SPONSORED_BY", t["ss"])] if t["ss"] else [])]}
                               for t in tl[:trial_limit]]})
    out.sort(key=lambda r: (-r["phase_rank"], -r["trial_count"], r["peer"] or ""))
    share = model_n / len(out) if out else 0.0
    label = "模型判定汇总" if share > rules["model_share_limit"] else None
    return attach_versions(engine, info, {"drug": drug, "peer_count": len(out), "model_share": round(share, 3), "count_label": label,
                        "ledger": [{"gene": r["gene"], "peer": r["peer"], "peer_keys": r["peer_keys"]} for r in out],
                        "peers": out[:limit], "own_targets": [{"gene": s, "steps": st} for s, st in own.items()],
                        "target_status": "known" if own else "unknown",
                        "note": None if own else "靶点未知（没有带出处的靶点线，不猜；补上一条有出处的靶点线之前不返回同行）"}, ["靶点", "认到骨架"])


# ── 2. 机构和集团的活动 ───────────────────────────────────────────────
def org_activity(engine, ref: str, limit: int = 200, build_id: int | None = None) -> dict:
    info = graph_info(engine, build_id)
    key = resolve_org(ref)
    fields = "{.source_kind, .ref, .date}"
    members = read("MATCH (o:Org {key: $k}) OPTIONAL MATCH (o)-[:BELONGS_TO_GROUP*0..3]->(g:Org) WITH collect(DISTINCT g) AS gs "
                   "UNWIND gs AS g OPTIONAL MATCH (g)<-[:BELONGS_TO_GROUP*0..3]-(m:Org) WITH collect(DISTINCT m) AS ms UNWIND ms AS m "
                   "RETURN m.key AS key, m.name AS name", {"k": key}) or [{"key": key, "name": None}]
    rows = read(f"MATCH (t:Trial)-[ss:SPONSORED_BY]->(m:Org) WHERE m.key IN $ks "
                f"RETURN t.nct AS nct, t.phases AS phases, t.status AS status, t.first_posted AS first_posted, m.key AS org, m.name AS org_name, "
                f"ss{fields} AS step ORDER BY t.first_posted DESC", {"ks": [m["key"] for m in members]})
    group_known = len(members) > 1
    return attach_versions(engine, info, {"org": key, "group_members": members, "group": "已接入" if group_known else "集团：未接入（只返回这家机构自己的试验）",
                        "trial_count": len(rows), "trials": [{**{k: r[k] for k in ("nct", "phases", "status", "first_posted", "org", "org_name")},
                                                              "steps": [_step("SPONSORED_BY", r["step"])]} for r in rows[:limit]]},
                 ["申请", "监管", "交易", "集团"])


def masked_sponsors(trials: list[dict]) -> list[str]:
    """（纯函数）试验清单里的申办方，按原名去重后再隐去个人姓名：两个不同的个人申办各占一行，计数和原来一样。"""
    first = {}
    for t in trials:
        if t.get("sponsor") and t["sponsor"] not in first:
            first[t["sponsor"]] = t.get("sponsor_class")
    return [person_names.shown(n, first[n]) for n in sorted(first)]


# ── 3. 药的全部试验、申请、监管事件，按时间排 ──────────────────────────
def timeline(engine, ref: str, limit: int = 500, build_id: int | None = None) -> dict:
    info = graph_info(engine, build_id)
    drug = resolve_drug(engine, info, ref)
    fields = "{.source_kind, .ref, .date}"
    rows = read(f"MATCH (t:Trial)-[tt:TESTS]->(d:Drug) WHERE d.key IN $ks OPTIONAL MATCH (t)-[ss:SPONSORED_BY]->(o:Org) "
                f"RETURN DISTINCT t.nct AS nct, t.phases AS phases, t.status AS status, t.first_posted AS first_posted, o.name AS sponsor, "
                f"t.sponsor_class AS sponsor_class, tt{fields} AS tt, ss{fields} AS ss", {"ks": [d["key"] for d in drug]})
    events = [{"kind": "trial", "date": r["first_posted"] or (r["tt"] or {}).get("date") or "", "nct": r["nct"], "phases": r["phases"],
               "status": r["status"], "sponsor": person_names.shown(r["sponsor"], r.get("sponsor_class")),
               "steps": [_step("TESTS", r["tt"]), *([_step("SPONSORED_BY", r["ss"])] if r["ss"] else [])]} for r in rows]
    events.sort(key=lambda e: (e["date"] == "", e["date"]))  # 日期缺的排最后
    return attach_versions(engine, info, {"drug": drug, "event_count": len(events), "events": events[:limit],
                        "undated": sum(1 for e in events if not e["date"])}, ["申请", "监管"])


# ── 4. 这个药在这个病上以前有没有三期 ─────────────────────────────────
def phase3_history(*args, **kwargs):
    raise NotReady("等 M11 的伪代码定了'三期'的口径再做（卡 M54 裁定第 4 条）")


# ── R10 临场查询 ──────────────────────────────────────────────────────
BLOCK = re.compile(r"(?i)\b(CREATE|MERGE|SET|DELETE|REMOVE|DROP|LOAD\s+CSV|FOREACH)\b|CALL\s+(dbms|apoc|db\.(create|drop))")


def adhoc(engine, statement: str, params: dict | None = None, build_id: int | None = None) -> dict:
    """只读、30 秒、最多 1000 行；语句和前 200 行结果存进 atlas_graph_adhoc。只给产品探索用，结果不进卡。"""
    from sqlalchemy import text

    params = params or {}
    started, error, rows = time.time(), None, []
    bid = build_id or (APP.GRAPH_QUERY_BUILD or None)
    try:
        if BLOCK.search(statement):
            raise PermissionError("语句里有写操作或系统调用的关键字，不执行")
        rows = read(statement, params, timeout=30, max_rows=1000)
    except Exception as e:
        error = f"{type(e).__name__}: {str(e)[:300]}"
    elapsed = int((time.time() - started) * 1000)
    if bid is None:
        with engine.connect() as conn:
            bid = conn.execute(text("SELECT build_id FROM atlas_graph_builds WHERE status='active'")).scalar()
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO atlas_graph_adhoc (build_id, statement, params, row_count, rows_head, elapsed_ms, error) "
                          "VALUES (:b, :s, CAST(:p AS jsonb), :n, CAST(:r AS jsonb), :e, :x)"),
                     {"b": bid, "s": statement, "p": json.dumps(params, default=str), "n": len(rows),
                      "r": json.dumps(rows[:200], default=str, ensure_ascii=False), "e": elapsed, "x": error})
    return {"ok": error is None, "rows": len(rows), "elapsed_ms": elapsed, "error": error, "head": rows[:20], "note": "探索结果，不进卡"}


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m core_engine.graph_query")
    sub = parser.add_subparsers(dest="command", required=True)
    a = sub.add_parser("adhoc", help="跑一条只读的临场查询，语句和结果存档")
    a.add_argument("--file", required=True)
    a.add_argument("--param", action="append", default=[], help="k=v，可多次")
    p = sub.add_parser("peers", help="同靶点还有谁")
    p.add_argument("ref")
    p.add_argument("--build", type=int, default=None)
    args = parser.parse_args(argv)
    try:
        from db.session import get_engine

        engine = get_engine()
        if args.command == "adhoc":
            params = dict(x.split("=", 1) for x in args.param)
            result = adhoc(engine, Path(args.file).read_text(encoding="utf-8"), params)
        else:
            result = peers(engine, args.ref, build_id=args.build)
    except Exception as e:
        logger.error(f"[graph_query] 失败：{type(e).__name__}：{e}")
        print(json.dumps({"error": f"{args.command}_failed", "kind": type(e).__name__, "message": str(e)[:300]}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
