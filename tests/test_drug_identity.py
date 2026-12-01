"""core_engine/drug_identity.py、public_db.py（M52）：resolve 写 drug.identity 说法、重复跑不涨行、census 模式不写、复核要出处、换骨架版本重对、公开库导入。
临时库 atlas_test_<随机>（同 test_objects_reset.py），真库一行不碰；骨架和公开库的数据是自己造的几行。"""
import json
import sqlite3
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

from core_engine import drug_identity as di
from core_engine import objects, public_db

VERSIONS = Path(__file__).resolve().parents[1] / "migration" / "versions"
CFG = di.load_config()


@pytest.fixture
def ieng(engine):  # noqa: F811
    with engine.begin() as conn:
        for f in ("V020", "V021", "V027", "V028", "V029", "V031"):
            conn.exec_driver_sql(next(VERSIONS.glob(f"{f}__*.sql")).read_text(encoding="utf-8"))
        conn.execute(text("INSERT INTO atlas_skeleton_versions (version_id, name, version, dataset_doi, license, status) VALUES (1, 'OptimusKG', '3.2', 'd', 'l', 'active')"))
        conn.execute(text("INSERT INTO atlas_skel_nodes (version_id, node_id, kind, id_scheme, id_value, name) VALUES "
                          "(1, 'CHEMBL1', 'drug', 'chembl', 'CHEMBL1', 'SHR-A1811'), (1, 'CHEMBL2', 'drug', 'chembl', 'CHEMBL2', 'Trastuzumab'), "
                          "(1, 'DRUGBANK:DB00072', 'drug', 'drugbank', 'DB00072', 'Trastuzumab')"))
        conn.execute(text("INSERT INTO atlas_skel_aliases (version_id, node_id, alias_norm, alias, alias_kind) VALUES "
                          "(1, 'CHEMBL1', 'shr a1811', 'SHR-A1811', 'name'), (1, 'CHEMBL2', 'trastuzumab', 'Trastuzumab', 'name'), (1, 'DRUGBANK:DB00072', 'trastuzumab', 'Trastuzumab', 'name')"))
        conn.execute(text("INSERT INTO atlas_skel_same_drug (version_id, chembl_node_id, drugbank_node_id, name, status) VALUES (1, 'CHEMBL2', 'DRUGBANK:DB00072', 'Trastuzumab', 'paired')"))
        for oid, scheme, value, name in [("drug:dev_code:SHRA1811", "dev_code", "SHRA1811", "SHR-A1811"), ("drug:name:trastuzumab", "name", "trastuzumab", "Trastuzumab"),
                                         ("drug:dev_code:HRS7535", "dev_code", "HRS7535", "HRS-7535"), ("drug:name:newdrugx", "name", "newdrugx", "newdrugx")]:
            objects._upsert_object(conn, {"object_id": oid, "kind": "drug", "id_scheme": scheme, "id_value": value, "name": name})
        objects._upsert_object(conn, {"object_id": "trial:nct:NCT00000001", "kind": "trial", "id_scheme": "nct", "id_value": "NCT00000001", "name": ""})
        td = [{"object_id": o, "name": n} for o, n in [("drug:dev_code:SHRA1811", "SHR-A1811"), ("drug:name:trastuzumab", "Trastuzumab"),
                                                       ("drug:dev_code:HRS7535", "HRS-7535"), ("drug:name:newdrugx", "newdrugx")]]
        objects.append_claim(conn, {"subject_id": "trial:nct:NCT00000001", "predicate": "trial.test_drugs", "value": {"drugs": td, "arm_unknown": False},
                                    "method": "registry", "version_id": "v1", "quote": "x"})
        objects.append_claim(conn, {"subject_id": "trial:nct:NCT00000001", "predicate": "trial.drug_aliases", "method": "registry", "version_id": "v1", "quote": "x",
                                    "value": {"items": [{"drug": "drug:name:newdrugx", "name": "newdrugx", "other_names": ["Trastuzumab"]}]}})
    return engine


def test_resolve_writes_identity_claims_once_and_summarises(ieng):
    assert di.build_alias_index(ieng) == {"alias_rows": 2}
    with ieng.connect() as conn:
        idx = di.load_index(conn)
        drugs, trials_of = di.drugs_from_atlas(conn, CFG)
    res = di.resolve_many(drugs, idx, CFG)
    s = di.summarize(res, drugs, trials_of, idx)
    # SHR-A1811、Trastuzumab 挂骨架；newdrugx 的别名栏写了 Trastuzumab（骨架里的名字）也挂骨架；HRS-7535 新建
    assert (s["names_total"], s["skeleton"], s["new"], s["human"], s["trials_with_skeleton_drug"]) == (4, 3, 1, 0, 1)
    assert di.write_identity(ieng, res) == 4 and di.write_identity(ieng, res) == 0  # 重复跑不涨行
    with ieng.connect() as conn:
        n = conn.execute(text("SELECT count(*) FROM atlas_claims WHERE predicate='drug.identity'")).scalar()
        method = conn.execute(text("SELECT method FROM atlas_claims WHERE subject_id='drug:name:trastuzumab' AND predicate='drug.identity'")).scalar()
    assert n == 4 and method == "public_db"


def test_census_mode_never_writes(ieng, capsys, monkeypatch, tmp_path):
    f = tmp_path / "ncts.txt"
    f.write_text("NCT00000001\n")
    import db.session
    monkeypatch.setattr(db.session, "get_engine", lambda: ieng)
    assert di.main(["resolve", "--from", "census", "--ncts", str(f)]) in (0, 1)  # 没有普查盘快照：名字是 0 个，也不报错、不写
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out.get("dry_run") is True and out["db"].startswith("atlas_test_")
    with ieng.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM atlas_claims WHERE predicate='drug.identity'")).scalar() == 0


def test_review_needs_evidence_and_relink_finds_nodes_in_the_new_version(ieng):
    assert di.review(ieng, "drug:name:newdrugx", "new", "", "x")["ok"] is False  # 没有出处不写
    assert di.review(ieng, "drug:name:newdrugx", "new", "公司官网 https://example.org/pipeline", "tester") == {"ok": True, "added": 1}
    with ieng.connect() as conn:
        idx = di.load_index(conn)
        drugs, trials_of = di.drugs_from_atlas(conn, CFG)
    di.write_identity(ieng, di.resolve_many(drugs, idx, CFG))
    with ieng.begin() as conn:  # 第二版骨架：只有 SHR-A1811 的节点，没有 Trastuzumab（newdrugx 已人工复核为 new，不挂骨架，不在重对之列）
        conn.execute(text("UPDATE atlas_skeleton_versions SET status='previous' WHERE version_id=1"))
        conn.execute(text("INSERT INTO atlas_skeleton_versions (version_id, name, version, dataset_doi, license, status) VALUES (2, 'OptimusKG', '3.3', 'd', 'l', 'active')"))
        conn.execute(text("INSERT INTO atlas_skel_nodes (version_id, node_id, kind, id_scheme, id_value, name) VALUES (2, 'CHEMBL1', 'drug', 'chembl', 'CHEMBL1', 'SHR-A1811')"))
    out = di.relink(ieng, 1, 2)
    assert out["relinked"] == 1 and out["not_found"] == 1 and {x["node"] for x in out["not_found_list"]} == {"CHEMBL2"}


def test_review_list_lists_people_and_check_failures(ieng):
    with ieng.begin() as conn:
        objects.append_claim(conn, {"subject_id": "drug:name:newdrugx", "predicate": "drug.identity", "method": "registry", "version_id": None, "quote": "",
                                    "value": {"anchor": {"type": "human"}, "status": "human", "step": "alias_exact", "reason": "r", "candidates": [], "checks": {}}})
    assert di.review_list(ieng)["count"] == 1


def test_public_db_import_ncit_and_chembl_from_small_fake_files(ieng, tmp_path):
    rows = ["C100\thttp://x#C100\tC1\tRivoceranib|Apatinib\tA VEGFR2 inhibitor.\tRivoceranib\tActive\tPharmacologic Substance",
            "C1\thttp://x#C1\t\tVEGFR2 Inhibitor\tparent\tVEGFR2 Inhibitor\tActive\tPharmacologic Substance",
            "C777\thttp://x#C777\tC1\tGC101\tTIL\tGC101\tActive\tImmunologic Factor"]
    z = tmp_path / "Thesaurus.FLAT.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("Thesaurus.txt", "\n".join(rows) + "\n")
    out = public_db.import_source(ieng, "ncit", z, "26.10d")
    assert (out["concepts"], out["names"]) == (3, 4)
    db = tmp_path / "chembl.db"
    c = sqlite3.connect(db)
    c.executescript("""
      CREATE TABLE molecule_dictionary (molregno INT, chembl_id TEXT, pref_name TEXT, molecule_type TEXT, max_phase REAL);
      CREATE TABLE molecule_hierarchy (molregno INT, parent_molregno INT);
      CREATE TABLE molecule_synonyms (molregno INT, synonyms TEXT);
      CREATE TABLE drug_mechanism (mec_id INT, molregno INT, mechanism_of_action TEXT, action_type TEXT, tid INT);
      CREATE TABLE target_dictionary (tid INT, chembl_id TEXT, pref_name TEXT, target_type TEXT);
      CREATE TABLE target_components (tid INT, component_id INT);
      CREATE TABLE component_synonyms (component_id INT, component_synonym TEXT, syn_type TEXT);
      INSERT INTO molecule_dictionary VALUES (1, 'CHEMBL1', 'TRASTUZUMAB', 'Antibody', 4), (2, 'CHEMBL2', NULL, 'Small molecule', NULL);
      INSERT INTO molecule_hierarchy VALUES (1, 1), (2, 2);
      INSERT INTO molecule_synonyms VALUES (1, 'Herceptin'), (2, 'AB-123');
      INSERT INTO drug_mechanism VALUES (10, 1, 'Receptor tyrosine-protein kinase erbB-2 inhibitor', 'INHIBITOR', 5);
      INSERT INTO target_dictionary VALUES (5, 'CHEMBL1824', 'ERBB2', 'SINGLE PROTEIN');
      INSERT INTO target_components VALUES (5, 50);
      INSERT INTO component_synonyms VALUES (50, 'ERBB2', 'GENE_SYMBOL'), (50, 'HER2', 'GENE_SYMBOL');
    """)
    c.commit()
    c.close()
    out = public_db.import_source(ieng, "chembl", db, "37")
    assert (out["molecules"], out["mechanisms"], out["mechanisms_with_gene"]) == (2, 1, 1)
    vid = out["version_id"]
    public_db.activate(ieng, "chembl", vid)
    with ieng.connect() as conn:
        assert di.pubdb_version(conn, "chembl") == vid
        idx = di.load_index(conn)
    assert idx.chembl_names["herceptin"] == {"CHEMBL1"} and idx.chembl_compact["AB123"] == {"CHEMBL2"}
    with pytest.raises(ValueError):  # 已经是 active 的不能再切
        public_db.activate(ieng, "chembl", vid)


def test_the_auto_approve_shortcut_is_off_for_drugs():
    src = (Path(__file__).resolve().parents[1] / "db" / "repository.py").read_text(encoding="utf-8")
    assert 'existing_ent.review_status == "pending" and existing_ent.entity_type != "Drug"' in src


def test_trial_plan_adds_drug_aliases_only_when_the_registry_gives_other_names():
    item = {"source_id": "clinicaltrials", "source_record_id": "NCT01234567", "version_id": "a" * 64,
            "facts": {"trial_id": "NCT01234567", "arm_groups": [{"type": "EXPERIMENTAL", "interventionNames": ["Drug: SHR-A1811"]}],
                      "interventions": [{"type": "DRUG", "name": "SHR-A1811", "otherNames": ["Trastuzumab rezetecan", " "]}]}}
    plan = objects.trial_plan(item)
    c = next(x for x in plan["claims"] if x["predicate"] == "trial.drug_aliases")
    assert c["value"]["items"] == [{"drug": "drug:dev_code:SHRA1811", "name": "SHR-A1811", "other_names": ["Trastuzumab rezetecan"]}]
    item["facts"]["interventions"][0].pop("otherNames")
    assert not any(x["predicate"] == "trial.drug_aliases" for x in objects.trial_plan(item)["claims"])
