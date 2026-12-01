"""core_engine/inventory.py（M55-R5）：对象册计数。跑在临时测试库 atlas_test_<随机>（同 test_objects_reset.py），真库一行不碰。"""
import json
from pathlib import Path

from sqlalchemy import text
import pytest
from test_objects_reset import engine as base_engine, no_real_database  # noqa: F401  (fixtures)

from core_engine import inventory

V029 = Path(__file__).resolve().parents[1] / "migration" / "versions" / "V029__skeleton.sql"


@pytest.fixture
def engine(base_engine):  # noqa: F811
    """临时测试库再加骨架表（V029）：计数接口现在会读在用的骨架版本。"""
    with base_engine.begin() as conn:
        conn.exec_driver_sql(V029.read_text(encoding="utf-8"))
    return base_engine


def obj(conn, kind, key):
    conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) VALUES (:i, :k, 's', :v, '')"),
                 {"i": f"{kind}:{key}", "k": kind, "v": key})


def claim(conn, subject, predicate, value):
    conn.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method, version_id) "
                      "VALUES (:s, :p, CAST(:v AS jsonb), 'registry', 'v')"), {"s": subject, "p": predicate, "v": json.dumps(value)})


def skeleton_version(conn, status, version="3.2"):
    return conn.execute(text("INSERT INTO atlas_skeleton_versions (name, version, dataset_doi, license, status, activated_at) "
                             "VALUES ('OptimusKG', :v, 'doi:x', 'l', :s, CASE WHEN :s = 'active' THEN timestamptz '2026-12-01 10:00:00+00' END) "
                             "RETURNING version_id"), {"v": version, "s": status}).scalar()


def skel_node(conn, vid, kind, key):
    conn.execute(text("INSERT INTO atlas_skel_nodes (version_id, node_id, kind, id_scheme, id_value) VALUES (:v, :n, :k, 's', :n)"),
                 {"v": vid, "n": f"{kind}{key}", "k": kind})


def test_graph_counts_active_version_only_and_none_without_one(engine):  # noqa: F811
    with engine.begin() as conn:
        old = skeleton_version(conn, "previous", "3.1")
        skel_node(conn, old, "drug", 1)  # 别的版本的点不算
    assert inventory.counts(engine)["graph"] is None  # 没有在用版本
    with engine.begin() as conn:
        vid = skeleton_version(conn, "active")
        for kind, n in (("drug", 3), ("gene", 2), ("disease", 1)):
            for i in range(n):
                skel_node(conn, vid, kind, i)
    graph = inventory.counts(engine)["graph"]
    assert graph["nodes"] == {"drug": 3, "gene": 2, "disease": 1, "pathway": 0}  # 没有的类是 0
    assert (graph["name"], graph["version"]) == ("OptimusKG", "3.2") and graph["activated_at"].startswith("2026-12-01T10:00:00")


def test_empty_database_counts_zero_and_unbuilt_numbers_are_none(engine):  # noqa: F811
    got = inventory.counts(engine)
    assert got["kinds"] == {"org": 0, "drug": 0, "trial": 0, "condition": 0, "application": 0} and got["trials_linked"] == 0
    assert set(got["predicates"].values()) == {0} and got["china_orgs"] == 0
    assert got["jiangsu_orgs"] is None and got["drugs_with_target"] is None and got["graph"] is None


def test_counts_per_kind_and_latest_country(engine):  # noqa: F811
    with engine.begin() as conn:
        for key in ("a", "b", "c", "d"):
            obj(conn, "org", key)
        obj(conn, "condition", "mesh1")
        obj(conn, "trial", "NCT1")
        claim(conn, "org:a", "org.country", {"country": "us"})
        claim(conn, "org:a", "org.country", {"country": "CN"})  # 最新一条算
        claim(conn, "org:b", "org.country", {"country": "HK"})
        claim(conn, "org:c", "org.country", {"country": "us"})
        claim(conn, "org:d", "org.country", {"country": "CN", "country_method": "model", "needs_review": True})  # 要复核的不算中国
        claim(conn, "trial:NCT1", "trial.phase", ["PHASE3"])
        claim(conn, "trial:NCT1", "trial.phase", ["PHASE2"])
        claim(conn, "trial:NCT1", "trial.sponsor", {"object_id": "org:a"})
        claim(conn, "trial:NCT1", "trial.test_drugs", ["drug:x"])
    got = inventory.counts(engine)
    assert got["kinds"]["org"] == 4 and got["kinds"]["condition"] == 1 and got["kinds"]["trial"] == 1
    assert got["china_orgs"] == 2 and got["trials_linked"] == 1
    assert got["predicates"]["trial.phase"] == 1 and got["predicates"]["org.country"] == 4 and got["predicates"]["trial.status"] == 0


def test_rows_page_by_object_id_with_latest_claims_and_no_offset(engine):  # noqa: F811
    with engine.begin() as conn:
        for i in range(120):
            obj(conn, "org", f"o{i:03d}")
        obj(conn, "drug", "d1")
        obj(conn, "trial", "NCT1")
        claim(conn, "org:o000", "org.country", {"country": "us"})
        claim(conn, "org:o000", "org.country", {"country": "CN"})
    first = inventory.rows("org", None, ("org.country",), engine)
    second = inventory.rows("org", first["cursor"], ("org.country",), engine)
    third = inventory.rows("org", second["cursor"], (), engine)
    assert [len(first["rows"]), len(second["rows"]), len(third["rows"])] == [50, 50, 20] and third["cursor"] is None
    assert first["rows"][0]["id_value"] == "o000" and first["rows"][0]["claims"]["org.country"] == {"country": "CN"}  # 最新一条
    ids = [r["id_value"] for p in (first, second, third) for r in p["rows"]]
    assert ids == sorted(set(ids)) and len(ids) == 120  # 不漏不重，别的类不混进来
    try:
        inventory.rows("org", None, ("drop table",), engine)
        raise AssertionError("an unknown predicate must be refused")
    except ValueError:
        pass
