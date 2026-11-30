"""M54 自测用：在**临时库**里造对象册和说法。只在临时库里用，M53 做完就删。不进验收。

建图只读说法表（M54-R4），而普查盘不是说法表；正式库的对象册现在只有十几个试验。为了先建出一版像样的图，这里把正式库里最新一份
普查盘（atlas_census_members）和申办方国家表（atlas_sponsors）读出来，用和 M10 一样的谓词写成对象和说法（method=registry / model），写进临时库。
正式库只读（带 statement_timeout 和上限）；写只写名字以 atlas_test_ 开头的库。

  create                       建临时库 atlas_test_<随机>，上 V019 V020 V021 V022 V027 V029 V033，打印库名
  seed --db NAME [--link-skeleton]   复制普查盘和申办方、写对象和说法；--link-skeleton 再按"名字和骨架药的别名完全一致"补 drug.identity（M52 的替身，仅自测）
  drop --db NAME               删临时库
用 DB_NAME 环境变量指向临时库，就能让 skeleton import / graph_build 在临时库上跑。
"""
import json
import subprocess
import sys
import uuid
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.settings import APP  # noqa: E402
from core_engine.objects import drug_key, normalize_name, object_id  # noqa: E402

VERSIONS = ["V019__objects_claims", "V020__census", "V021__sponsors", "V022__claims_dates_condition", "V027__application",
            "V029__skeleton", "V033__graph"]
MIG = Path(__file__).resolve().parents[1] / "migration" / "versions"
ROWS = 100000  # 读正式库的上限


def psql(sql: str) -> None:
    subprocess.run(["sudo", "-n", "-u", "postgres", "psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", "postgres", "-c", sql], cwd="/", check=True,
                   capture_output=True)


def temp_engine(name: str):
    assert name.startswith("atlas_test_"), "只写 atlas_test_ 开头的库"
    return create_engine(make_url(APP.DB_URL).set(database=name))


def create() -> str:
    base = make_url(APP.DB_URL)
    name = "atlas_test_" + uuid.uuid4().hex[:10]
    psql(f'CREATE DATABASE {name} OWNER "{base.username}"')
    eng = temp_engine(name)
    with eng.begin() as conn:
        for v in VERSIONS:
            conn.exec_driver_sql((MIG / f"{v}.sql").read_text(encoding="utf-8"))
    eng.dispose()
    return name


def drop(name: str) -> None:
    assert name.startswith("atlas_test_")
    psql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def seed(name: str, link_skeleton: bool) -> dict:
    src = create_engine(APP.DB_URL)
    dst = temp_engine(name)
    with src.connect() as conn:
        conn.execute(text("SET statement_timeout = '60s'"))
        pull = conn.execute(text("SELECT pull_id, census_id, census_version FROM atlas_census_pulls WHERE ok ORDER BY pull_id DESC LIMIT 1")).one()
        members = conn.execute(text("SELECT * FROM atlas_census_members WHERE pull_id=:p ORDER BY nct LIMIT :n"), {"p": pull[0], "n": ROWS}).mappings().all()
        sponsors = conn.execute(text("SELECT name_norm, name, country FROM atlas_sponsors LIMIT :n"), {"n": ROWS}).mappings().all()
    country = {s["name_norm"]: s["country"] for s in sponsors}
    objects, claims = {}, []
    version = f"census-pull-{pull[0]}"

    def obj(kind, scheme, value, name_):
        oid = object_id(kind, scheme, value)
        objects.setdefault(oid, (oid, kind, scheme, value, name_ or ""))
        return oid

    for m in members:
        t = obj("trial", "nct", m["nct"], m["title"])
        sd = m["last_update_posted"]

        def add(pred, value, quote="", method="registry", event_date=None, subject=t):
            claims.append((subject, pred, json.dumps(value), method, version, quote, event_date, sd))

        add("trial.phase", m["phases"], ", ".join(m["phases"] or []))
        if m["status"]:
            add("trial.status", m["status"], m["status"])
        if m["first_posted"]:
            add("trial.first_posted", m["first_posted"].isoformat(), m["first_posted"].isoformat(), event_date=m["first_posted"])
        if m["lead_sponsor"]:
            norm = normalize_name(m["lead_sponsor"], org=True)
            org = obj("org", "registry_name", norm, m["lead_sponsor"])
            add("trial.sponsor", {"object_id": org, "name": m["lead_sponsor"]}, m["lead_sponsor"])
            add("trial.sponsor_class", {"class": m["lead_class"]}, m["lead_class"] or "")
        drugs = {}
        for d in m["arm_drugs"] or []:
            scheme, value = drug_key(d)
            if value:
                drugs.setdefault(obj("drug", scheme, value, d), d)
        add("trial.test_drugs", {"drugs": [{"object_id": k, "name": v} for k, v in sorted(drugs.items())], "arm_unknown": False}, "; ".join(drugs.values()))
        conds = [obj("condition", "mesh", mid, mid) for mid in m["mesh_ids"] or []]
        add("trial.conditions", [{"object_id": c, "term": objects[c][4]} for c in conds], "; ".join(m["conditions"] or []))
        add("trial.condition_ancestors", [{"id": a, "term": a} for a in m["mesh_ancestors"] or []], "")
    for norm, c in country.items():
        if object_id("org", "registry_name", norm) in objects:
            claims.append((object_id("org", "registry_name", norm), "org.country", json.dumps({"country": c}), "model", None, "", None, None))
    links = 0
    with dst.begin() as conn:
        from psycopg2.extras import execute_values

        raw = conn.connection
        with raw.cursor() as cur:
            execute_values(cur, "INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) VALUES %s ON CONFLICT DO NOTHING", list(objects.values()),
                           page_size=5000)
            execute_values(cur, "INSERT INTO atlas_claims (subject_id, predicate, value, method, version_id, quote, event_date, source_date) VALUES %s",
                           claims, template="(%s, %s, CAST(%s AS jsonb), %s, %s, %s, %s, %s)", page_size=5000)
        if link_skeleton:  # M52 的替身：药对象的名字和骨架药别名完全一致（同一个药的节点一个或一对）才写 drug.identity
            vid = conn.execute(text("SELECT version_id FROM atlas_skeleton_versions WHERE status IN ('active','ready','previous') "
                                    "ORDER BY version_id DESC LIMIT 1")).scalar()
            names = {o[0]: o[3] for o in objects.values() if o[1] == "drug" and o[2] == "name"}
            hits = {}
            for r in conn.execute(text("SELECT a.alias_norm, a.node_id FROM atlas_skel_aliases a JOIN atlas_skel_nodes n USING (version_id, node_id) "
                                       "WHERE a.version_id=:v AND n.kind='drug' AND a.alias_norm = ANY(:n)"), {"v": vid, "n": sorted(set(names.values()))}):
                hits.setdefault(r[0], set()).add(r[1])
            pairs = {(r[0], r[1]) for r in conn.execute(text("SELECT chembl_node_id, drugbank_node_id FROM atlas_skel_same_drug WHERE version_id=:v "
                                                             "AND status='paired'"), {"v": vid})}
            rows = []
            for oid, nm in names.items():
                ids = sorted(hits.get(nm, []), key=lambda x: (not x.startswith("CHEMBL"), x))
                if ids and (len(ids) == 1 or (len(ids) == 2 and (ids[0], ids[1]) in pairs)):
                    anchor = {"type": "skeleton", "skeleton": "optimuskg", "node_ids": ids}
                    rows.append((oid, "drug.identity", json.dumps({"anchor": anchor, "status": "matched", "step": "alias_exact"}), "registry",
                                 None, nm, None, None))
            if rows:
                with raw.cursor() as cur:
                    execute_values(cur, "INSERT INTO atlas_claims (subject_id, predicate, value, method, version_id, quote, event_date, source_date) VALUES %s",
                                   rows, template="(%s, %s, CAST(%s AS jsonb), %s, %s, %s, %s, %s)")
            links = len(rows)
    dst.dispose()
    return {"db": name, "pull_id": pull[0], "trials": len(members), "objects": len(objects), "claims": len(claims), "identity_links": links}


def main(argv=None) -> int:
    import argparse

    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("create")
    s = sub.add_parser("seed")
    s.add_argument("--db", required=True)
    s.add_argument("--link-skeleton", action="store_true")
    sub.add_parser("drop").add_argument("--db", required=True)
    a = p.parse_args(argv)
    if a.cmd == "create":
        print(json.dumps({"db": create()}))
    elif a.cmd == "seed":
        print(json.dumps(seed(a.db, a.link_skeleton), default=str))
    else:
        drop(a.db)
        print(json.dumps({"dropped": a.db}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
