"""core_engine/graph_build.py 的导出和切换（M54）：画哪些线、出处门、药对象并进骨架药、骨架外药的靶点说法、确定性、切换回滚、A6 审计。
数据库是临时测试库 atlas_test_<随机>（真库一行不碰）；数据是自己造的几行。不需要真的 Neo4j。
最后一个用例（默认跳过，ATLAS_GRAPH_IT=1 才跑）用真的 neo4j-admin 容器导一份小图，核对导入打印的点线数。"""
import csv
import hashlib
import json
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from test_objects_reset import no_real_database, psql  # noqa: F401  (fixture, helper)

from config.settings import APP
from core_engine import graph_build

REPO = Path(__file__).resolve().parents[1]
VERSIONS = ["V019__objects_claims", "V020__census", "V021__sponsors", "V022__claims_dates_condition", "V027__application", "V029__skeleton",
            "V033__graph"]
RULES = graph_build.load_rules()


@pytest.fixture
def engine():
    base = make_url(APP.DB_URL)
    name = "atlas_test_" + uuid.uuid4().hex[:10]
    psql(f'CREATE DATABASE {name} OWNER "{base.username}"')
    eng = create_engine(base.set(database=name))
    try:
        assert eng.url.database.startswith("atlas_test_")
        with eng.begin() as conn:
            for v in VERSIONS:
                conn.exec_driver_sql((REPO / "migration" / "versions" / f"{v}.sql").read_text(encoding="utf-8"))
        yield eng
    finally:
        eng.dispose()
        psql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def seed_skeleton(eng) -> int:
    with eng.begin() as c:
        vid = c.execute(text("INSERT INTO atlas_skeleton_versions (name, version, dataset_doi, license, status) "
                             "VALUES ('OptimusKG', '3.2', 'doi:x', 'CC BY-NC-SA 4.0', 'ready') RETURNING version_id")).scalar()
        nodes = [("drug", "CHEMBL1", "chembl", "Camrelizumab", None, {}), ("drug", "DRUGBANK:DB1", "drugbank", "camrelizumab", None, {}),
                 ("drug", "CHEMBL2", "chembl", "Pembrolizumab", None, {}), ("drug", "CHEMBL3", "chembl", "Aspirin", None, {}),
                 ("gene", "ENSG1", "ensembl", "programmed cell death 1", "PDCD1", {}), ("gene", "ENSG2", "ensembl", "cyclooxygenase", "PTGS1", {}),
                 ("disease", "EFO_1", "efo", "carcinoma", None, {"xrefs": ["MESH:D002277"]}), ("disease", "EFO_2", "efo", "lung carcinoma", None, {}),
                 ("pathway", "REACT:R-1", "reactome", "PD-1 signaling", None, {})]
        for kind, nid, scheme, name, symbol, xrefs in nodes:
            c.execute(text("INSERT INTO atlas_skel_nodes (version_id, node_id, kind, id_scheme, id_value, name, symbol, xrefs) "
                           "VALUES (:v, :n, :k, :s, :n, :nm, :sy, CAST(:x AS jsonb))"),
                      {"v": vid, "n": nid, "k": kind, "s": scheme, "nm": name, "sy": symbol, "x": json.dumps(xrefs)})
        edges = [("drug_gene", "CHEMBL1", "ENSG1", "INHIBITOR", True), ("drug_gene", "DRUGBANK:DB1", "ENSG1", "TARGET", True),
                 ("drug_gene", "CHEMBL2", "ENSG1", "INHIBITOR", True), ("drug_gene", "CHEMBL3", "ENSG2", "INHIBITOR", True),
                 ("drug_gene", "CHEMBL3", "ENSG1", "ENZYME", False),
                 ("pathway_gene", "REACT:R-1", "ENSG1", "INTERACTS_WITH", None),  # 通路在前、基因在后：图里要改成基因指向通路
                 ("disease_disease", "EFO_1", "EFO_2", "PARENT", None),
                 ("drug_disease", "CHEMBL1", "EFO_2", "INDICATION", None), ("drug_disease", "CHEMBL1", "EFO_1", "CONTRAINDICATION", None),
                 ("drug_disease", "CHEMBL3", "EFO_1", "OFF_LABEL_USE", None)]
        for no, (kind, src, dst, rel, is_target) in enumerate(edges, 1):
            c.execute(text("INSERT INTO atlas_skel_edges (version_id, edge_no, edge_kind, src_id, dst_id, relation, is_target, source_dbs) "
                           "VALUES (:v, :n, :k, :s, :d, :r, :t, ARRAY['OPEN_TARGETS'])"), {"v": vid, "n": no, "k": kind, "s": src, "d": dst, "r": rel, "t": is_target})
        c.execute(text("INSERT INTO atlas_skel_same_drug VALUES (:v, 'CHEMBL1', 'DRUGBANK:DB1', 'camrelizumab', 'paired'), "
                       "(:v, 'CHEMBL2', 'DRUGBANK:DB1', 'x', 'ambiguous')"), {"v": vid})
    return vid


def seed_objects(eng, identity: bool = False, targets: bool = False):
    objs = [("trial:nct:NCT1", "trial", "nct", "NCT1", "A trial"), ("trial:nct:NCT2", "trial", "nct", "NCT2", "B trial"),
            ("org:registry_name:hengrui", "org", "registry_name", "hengrui", "Hengrui"),
            ("condition:mesh:D002277", "condition", "mesh", "D002277", "Carcinoma"),
            ("drug:name:camrelizumab", "drug", "name", "camrelizumab", "Camrelizumab"), ("drug:dev_code:SHRA1811", "drug", "dev_code", "SHRA1811", "SHR-A1811")]
    with eng.begin() as c:
        for o in objs:
            c.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) VALUES (:a, :b, :c, :d, :e)"), dict(zip("abcde", o)))

        def claim(subject, pred, value, method="registry", source_date="2026-01-02"):
            return c.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method, source_date) VALUES (:s, :p, CAST(:v AS jsonb), :m, :d) "
                                  "RETURNING claim_id"), {"s": subject, "p": pred, "v": json.dumps(value), "m": method, "d": source_date}).scalar()

        for t, ph in (("trial:nct:NCT1", ["PHASE2", "PHASE3"]), ("trial:nct:NCT2", ["PHASE1"])):
            claim(t, "trial.phase", ph)
            claim(t, "trial.sponsor", {"object_id": "org:registry_name:hengrui", "name": "Hengrui"})
            claim(t, "trial.conditions", [{"object_id": "condition:mesh:D002277", "term": "Carcinoma"}])
        claim("trial:nct:NCT1", "trial.test_drugs", {"drugs": [{"object_id": "drug:name:camrelizumab", "name": "Camrelizumab"},
                                                               {"object_id": "drug:name:ghost", "name": "Ghost"}], "arm_unknown": False})  # ghost 没有对象
        claim("trial:nct:NCT2", "trial.test_drugs", {"drugs": [{"object_id": "drug:dev_code:SHRA1811", "name": "SHR-A1811"}], "arm_unknown": False})
        claim("trial:nct:NCT2", "trial.condition_ancestors", [{"id": "D009369", "term": "Neoplasms"}])
        claim("org:registry_name:hengrui", "org.country", {"country": "CN"}, "model", None)
        if identity:  # 药门只认 status=matched 的认药；SHR-A1811 认到的骨架节点不在这一版，它自己是一个骨架外药点
            claim("drug:name:camrelizumab", "drug.identity", {"status": "matched", "anchor": {"type": "skeleton", "node_ids": ["CHEMBL1", "DRUGBANK:DB1"]}},
                  "registry", None)
            claim("drug:dev_code:SHRA1811", "drug.identity", {"status": "matched", "anchor": {"type": "skeleton", "node_ids": ["CHEMBL_NOT_IN_THIS_VERSION"]}},
                  "registry", None)
        if targets:
            tgt = {"targets": [{"gene_node": "ENSG1", "symbol": "PDCD1", "action": "INHIBITOR", "source": {"kind": "nci", "name": "NCIt"}}]}
            claim("drug:dev_code:SHRA1811", "drug.target.nci", tgt, "registry", None)
            claim("drug:dev_code:SHRA1811", "drug.target.model", tgt, "model", None)
            claim("drug:dev_code:SHRA1811", "drug.target.skeleton", tgt, "registry", None)  # 不读：骨架自己的边已经画了


def run_export(eng, vid, tmp: Path):
    tmp.mkdir(parents=True, exist_ok=True)
    with eng.connect() as conn:
        return graph_build.export_csv(conn, vid, tmp, RULES)


def rows(tmp: Path, name: str) -> list[dict]:
    p = tmp / name
    return list(csv.DictReader(p.open(encoding="utf-8"))) if p.exists() else []


def test_only_the_lines_the_rules_allow(engine, tmp_path):
    vid = seed_skeleton(engine)
    exp = run_export(engine, vid, tmp_path)
    out = exp["out"]
    assert out.rels["TARGETS"] == 4  # 骨架四条靶点边；酶那条不画
    assert out.rels["INDICATED_FOR"] == 1 and out.rels["SUBTYPE_OF"] == 1 and out.rels["IN_PATHWAY"] == 1
    assert out.rels["SAME_DRUG_IN_SKELETON"] == 1  # 只画 paired，ambiguous 不画
    by_rule = dict(out.by_rule)
    assert by_rule["drug_gene非靶点关系(酶/转运体/载体)"] == 1
    assert by_rule["drug_disease只画适应症，不画CONTRAINDICATION"] == 1 and by_rule["drug_disease只画适应症，不画OFF_LABEL_USE"] == 1
    assert by_rule["同名对不画(ambiguous)"] == 1
    path = rows(tmp_path, "rel_IN_PATHWAY.csv")[0]
    assert (path[":START_ID"], path[":END_ID"]) == ("ENSG1", "REACT:R-1")  # 方向按点的种类：基因指向通路
    sub = rows(tmp_path, "rel_SUBTYPE_OF.csv")[0]
    assert (sub[":START_ID"], sub[":END_ID"]) == ("EFO_2", "EFO_1")  # from 是上级：下级指向上级
    assert out.nodes["Gene"] == 2 and exp["a1"]["gene"]["diff"] == 0


def test_provenance_gate_and_structure_lines(engine, tmp_path):
    vid = seed_skeleton(engine)
    seed_objects(engine)
    exp = run_export(engine, vid, tmp_path)
    out = exp["out"]
    assert out.skipped["TESTS"]["endpoint_missing"] == 1  # Ghost 没有药对象，线不建
    assert out.by_rule[graph_build.GATE_NOT_LINKED] == 2 and out.rels["TESTS"] == 0  # 没有认药说法的两个药对象过不了药门，试验线也不画
    for name in ("rel_TESTS.csv", "rel_STUDIES.csv", "rel_SPONSORED_BY.csv", "rel_TARGETS.csv", "rel_INDICATED_FOR.csv", "rel_SAME_AS.csv"):
        for r in rows(tmp_path, name):
            assert r["line_kind"] == "fact" and r["source_kind"] and r["ref"], name  # 事实线：来路和出处都不空
    same = rows(tmp_path, "rel_SAME_DRUG_IN_SKELETON.csv")[0]
    assert same["line_kind"] == "structure" and same["source_kind"] == "" and same["ref"].startswith("atlas_skel_same_drug:")  # 结构线：出处写清单名
    t = {r["ref"] for r in rows(tmp_path, "rel_TESTS.csv")}
    assert all(x.startswith("claim:") for x in t)
    same_as = rows(tmp_path, "rel_SAME_AS.csv")[0]  # 适应症 MeSH 号对骨架疾病的交叉编号
    assert (same_as[":START_ID"], same_as[":END_ID"]) == ("condition:mesh:D002277", "EFO_1")
    trial = {r["key:ID"]: r for r in rows(tmp_path, "node_trial.csv")}
    assert trial["trial:nct:NCT1"]["max_phase"] == "PHASE3" and trial["trial:nct:NCT2"]["condition_ancestors:string[]"] == "D009369"
    assert exp["a1"]["trial"]["diff"] == 0


def test_drug_object_absorbed_into_skeleton_drug_and_outside_target_lines(engine, tmp_path):
    vid = seed_skeleton(engine)
    seed_objects(engine, identity=True, targets=True)
    exp = run_export(engine, vid, tmp_path)
    out = exp["out"]
    outside = [r["key:ID"] for r in rows(tmp_path, "node_drug_outside.csv")]
    assert outside == ["drug:dev_code:SHRA1811"]  # Camrelizumab 的药对象并进骨架药，不另建点
    assert exp["a1"]["drug"] == {"graph": 5, "source": 5, "diff": 0}  # 骨架药 4 + 骨架外 1
    skel = {r["key:ID"]: r for r in rows(tmp_path, "node_drug_skeleton.csv")}
    assert skel["CHEMBL1"]["object_ids:string[]"] == "drug:name:camrelizumab"
    tests = {(r[":START_ID"], r[":END_ID"]) for r in rows(tmp_path, "rel_TESTS.csv")}
    assert ("trial:nct:NCT1", "CHEMBL1") in tests  # 试验线指向骨架药
    claim_targets = [r for r in rows(tmp_path, "rel_TARGETS.csv") if r["ref"].startswith("claim:")]
    assert sorted(r["source_kind"] for r in claim_targets) == ["registry"]  # drug.target.skeleton 不读；模型判的只是候选，不画
    assert [r["tier"] for r in claim_targets] == ["官方栏目原样"]
    assert exp["out"].by_rule["TARGETS 不画：来路是模型或规则判定（只是候选）"] == 1
    assert exp["skeleton_record"]["点回底图的一条线"]["原始文件"] == "drug_gene.parquet"
    assert all(r[":START_ID"] == "drug:dev_code:SHRA1811" and r[":END_ID"] == "ENSG1" for r in claim_targets)


def test_adc_payload_and_fc_effector_edges_are_not_targets(engine, tmp_path):
    """M24 靶点小件裁定第 3、4 条：ADC 的载荷、抗体连 Fc 受体/补体（只来自 DrugBank）不画成靶点；DrugBank 节点没有类型时借同名对那个节点的。"""
    with engine.begin() as c:
        vid = c.execute(text("INSERT INTO atlas_skeleton_versions (name, version, dataset_doi, license, status) "
                             "VALUES ('OptimusKG', '3.2', 'doi:x', 'x', 'ready') RETURNING version_id")).scalar()
        nodes = [("drug", "CHEMBL10", "Trastuzumab deruxtecan", "Antibody drug conjugate", None), ("drug", "DRUGBANK:DB10", "Trastuzumab deruxtecan", None, None),
                 ("drug", "CHEMBL11", "Bevacizumab", "Antibody", None), ("drug", "CHEMBL12", "Irinotecan", "Small molecule", None),
                 ("drug", "CHEMBL13", "Rozanolixizumab", "Antibody", None),
                 ("gene", "ENSG10", None, None, "ERBB2"), ("gene", "ENSG11", None, None, "TOP1"), ("gene", "ENSG12", None, None, "FCGR1A"),
                 ("gene", "ENSG13", None, None, "VEGFA"), ("gene", "ENSG14", None, None, "FCGRT")]
        for kind, nid, name, ntype, sym in nodes:
            c.execute(text("INSERT INTO atlas_skel_nodes (version_id, node_id, kind, id_scheme, id_value, name, symbol, node_type) "
                           "VALUES (:v, :n, :k, 'x', :n, :nm, :s, :t)"), {"v": vid, "n": nid, "k": kind, "nm": name, "s": sym, "t": ntype})
        edges = [("CHEMBL10", "ENSG10", ["HER2 inhibitor"], ["OPEN_TARGETS"]),            # 抗原：留
                 ("CHEMBL10", "ENSG11", ["DNA topoisomerase I inhibitor"], ["OPEN_TARGETS"]),   # 载荷：不算
                 ("DRUGBANK:DB10", "ENSG11", [], ["DRUG_BANK"]),                           # 没有机制描述，但 TOP1 是载荷指向过的基因：不算（类型借同名对）
                 ("CHEMBL12", "ENSG11", ["DNA topoisomerase I inhibitor"], ["OPEN_TARGETS"]),   # 小分子药本来就打 TOP1：留
                 ("CHEMBL11", "ENSG13", ["VEGF inhibitor"], ["OPEN_TARGETS"]), ("CHEMBL11", "ENSG12", [], ["DRUG_BANK"]),  # Fc 受体只来自 DrugBank：不算
                 ("CHEMBL13", "ENSG14", [], ["OPEN_TARGETS"])]                             # FCGRT 来自 Open Targets：真靶点，留
        for no, (src, dst, mech, dbs) in enumerate(edges, 1):
            c.execute(text("INSERT INTO atlas_skel_edges (version_id, edge_no, edge_kind, src_id, dst_id, relation, is_target, source_dbs, mechanisms) "
                           "VALUES (:v, :n, 'drug_gene', :s, :d, 'INHIBITOR', TRUE, :b, CAST(:m AS jsonb))"),
                      {"v": vid, "n": no, "s": src, "d": dst, "b": dbs, "m": json.dumps(mech)})
        c.execute(text("INSERT INTO atlas_skel_same_drug VALUES (:v, 'CHEMBL10', 'DRUGBANK:DB10', 'trastuzumab deruxtecan', 'paired')"), {"v": vid})
    exp = run_export(engine, vid, tmp_path)
    drawn = {(r[":START_ID"], r[":END_ID"]) for r in rows(tmp_path, "rel_TARGETS.csv")}
    assert drawn == {("CHEMBL10", "ENSG10"), ("CHEMBL12", "ENSG11"), ("CHEMBL11", "ENSG13"), ("CHEMBL13", "ENSG14")}
    assert exp["out"].by_rule["drug_gene不算靶点：ADC 的载荷"] == 2 and exp["out"].by_rule["drug_gene不算靶点：抗体的 Fc 受体/补体（只来自 DrugBank）"] == 1
    assert exp["rel_check"]["TARGETS"]["skeleton_written_or_skipped"] == 7 == exp["rel_check"]["TARGETS"]["graph"] + exp["rel_check"]["TARGETS"]["not_target_by_rule"]


def test_two_exports_of_the_same_input_are_byte_identical(engine, tmp_path):
    vid = seed_skeleton(engine)
    seed_objects(engine, identity=True, targets=True)
    a, b = tmp_path / "a", tmp_path / "b"
    run_export(engine, vid, a)
    run_export(engine, vid, b)
    sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()  # noqa: E731
    names = sorted(p.name for p in a.glob("*.csv"))
    assert names and names == sorted(p.name for p in b.glob("*.csv"))
    assert [sha(a / n) for n in names] == [sha(b / n) for n in names]


def test_small_pure_functions():
    order = RULES["phase_order"]
    assert graph_build.max_phase(["PHASE2", "PHASE3"], order) == "PHASE3" and graph_build.max_phase([], order) == ""
    assert graph_build.max_phase(["NA", "PHASE1"], order) == "PHASE1"
    m = "matched"
    identity = {"o1": {"value": {"status": m, "anchor": {"type": "object", "object_id": "o2"}}},
                "o2": {"value": {"status": m, "anchor": {"type": "skeleton", "node_ids": ["X", "CHEMBL9"]}}},
                "o3": {"value": {"status": "new", "anchor": {"type": "new"}}}, "o4": {"value": {"status": m, "anchor": {"type": "object", "object_id": "o4"}}}}
    skel = {"CHEMBL9"}
    assert graph_build.resolve_identity("o1", identity, skel) == "CHEMBL9"  # 跟过去，取骨架里存在的那个节点
    assert graph_build.resolve_identity("o3", identity, skel) == "o3" and graph_build.resolve_identity("o4", identity, skel) == "o4"
    assert graph_build.resolve_identity("nope", identity, skel) == "nope"
    assert graph_build.parse_import_output("IMPORT DONE in 1s.\nImported:\n  1,234 nodes\n  5,678 relationships\n") == {"nodes": 1234, "relationships": 5678}


def test_switch_rolls_back_when_the_new_graph_does_not_come_up(engine, tmp_path):
    calls, live = [], {}

    def ctl(action):
        calls.append(action)
        return 0

    def mk(status, d):
        with engine.begin() as c:
            return c.execute(text("INSERT INTO atlas_graph_builds (status, data_dir, counts) VALUES (:s, :d, CAST(:c AS jsonb)) RETURNING build_id"),
                             {"s": status, "d": str(d), "c": json.dumps({"nodes": {"Gene": 2}, "rels": {"TARGETS": 3}})}).scalar()

    old = mk("active", tmp_path / "builds" / "b1" / "data")
    new = mk("built", tmp_path / "builds" / "b2" / "data")
    (tmp_path / "builds" / "b1" / "data").mkdir(parents=True)
    (tmp_path / "builds" / "b2" / "data").mkdir(parents=True)
    graph_build.point(tmp_path / "active", tmp_path / "builds" / "b1" / "data")
    bad = graph_build.switch(engine, new, "测试", root=tmp_path, ctl=ctl, counts_fn=lambda: {"nodes": {"Gene": 1}, "rels": {}}, wait_seconds=3)
    assert bad["ok"] is False
    assert os.path.realpath(tmp_path / "active") == os.path.realpath(tmp_path / "builds" / "b1" / "data")  # 软链接改回
    with engine.connect() as c:
        st = dict(c.execute(text("SELECT build_id, status FROM atlas_graph_builds")).all())
    assert st == {old: "active", new: "failed"}
    new2 = mk("built", tmp_path / "builds" / "b2" / "data")
    good = graph_build.switch(engine, new2, "认了差异", root=tmp_path, ctl=ctl, counts_fn=lambda: {"nodes": {"Gene": 2}, "rels": {"TARGETS": 3}})
    assert good["ok"] and good["previous"] == old
    assert os.path.realpath(tmp_path / "active") == os.path.realpath(tmp_path / "builds" / "b2" / "data")
    assert os.path.realpath(tmp_path / "previous") == os.path.realpath(tmp_path / "builds" / "b1" / "data")
    with engine.connect() as c:
        st = dict(c.execute(text("SELECT build_id, status FROM atlas_graph_builds")).all())
    assert st[new2] == "active" and st[old] == "previous"
    with pytest.raises(RuntimeError):  # 只能切 built 的
        graph_build.switch(engine, new2, "再切一次", root=tmp_path, ctl=ctl, counts_fn=lambda: {})


def test_purge_only_retired_and_only_inside_builds(engine, tmp_path):
    with engine.begin() as c:
        ids = [c.execute(text("INSERT INTO atlas_graph_builds (status) VALUES (:s) RETURNING build_id"), {"s": s}).scalar() for s in ("retired", "active")]
    for i in ids:
        d = tmp_path / "builds" / f"b{i}" / "data" / "x"
        d.mkdir(parents=True)
        (d / "f.bin").write_bytes(b"1")
    res = graph_build.purge(engine, ids[0], root=tmp_path)
    assert res["ok"] and not (tmp_path / "builds" / f"b{ids[0]}").exists() and (tmp_path / "builds" / f"b{ids[1]}").exists()
    with pytest.raises(RuntimeError):
        graph_build.purge(engine, ids[1], root=tmp_path)


def test_audit_finds_no_write_statements_or_connection_addresses_outside(tmp_path):
    result = graph_build.audit(REPO)
    assert result["ok"], result
    bad = tmp_path / "radar"
    bad.mkdir()
    (bad / "c.py").write_text('URL = "bolt://127.0.0.1:17687"\n', encoding="utf-8")
    assert graph_build.audit(REPO, bad)["bioradar_hits"]


@pytest.mark.skipif(not os.environ.get("ATLAS_GRAPH_IT"), reason="要真的 neo4j 容器；ATLAS_GRAPH_IT=1 才跑")
def test_real_import_of_a_small_graph(engine, tmp_path):
    vid = seed_skeleton(engine)
    seed_objects(engine, identity=True, targets=True)
    root = tmp_path
    res = graph_build.build(engine, str(vid), root=root)
    assert res["ok"], res
    assert res["import"]["nodes"] == sum(res["nodes"].values()) and res["import"]["relationships"] == sum(res["rels"].values())
