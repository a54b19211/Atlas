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
        for f in ("V020", "V021", "V027", "V028", "V029", "V031", "V065"):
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


def test_alias_pair_candidates_are_written_once_as_possibly_same_and_never_over_a_human_decision(ieng):
    with ieng.begin() as conn:
        assert di._candidate_pair(conn, "drug:name:newdrugx", "drug:dev_code:HRS7535", "并排写") == 1
        assert di._candidate_pair(conn, "drug:name:newdrugx", "drug:dev_code:HRS7535", "并排写") == 0  # 重复跑不涨行
        assert di._candidate_pair(conn, "drug:dev_code:HRS7535", "drug:name:newdrugx", "并排写") == 0  # 反方向也算同一对
        objects.append_claim(conn, {"subject_id": "drug:dev_code:HRS7535", "predicate": "drug.possibly_same", "method": "reviewed", "version_id": None,
                                    "quote": "", "value": {"object_id": "drug:name:newdrugx", "status": "确认不同"}})
        objects.append_claim(conn, {"subject_id": "drug:name:newdrugx", "predicate": "drug.possibly_same", "method": "reviewed", "version_id": None,
                                    "quote": "", "value": {"object_id": "drug:dev_code:HRS7535", "status": "确认不同"}})  # 人判一次两边都写
        assert di._candidate_pair(conn, "drug:dev_code:HRS7535", "drug:name:newdrugx", "并排写") == 0  # 人判过的不盖
    from core_engine import judgments as J
    assert J.pending(kind="same_drug", engine=ieng)["counts"]["same_drug"] == 0


def test_spot_check_samples_each_auto_link_layer_with_a_fixed_seed(ieng, tmp_path):
    with ieng.begin() as conn:
        for i, (oid, via, step) in enumerate([("drug:dev_code:SHRA1811", "code", "strong_id"), ("drug:name:trastuzumab", "alias", "alias_exact"),
                                              ("drug:dev_code:HRS7535", "alias_stripped", "alias_exact")]):
            objects.append_claim(conn, {"subject_id": oid, "predicate": "drug.identity", "method": "public_db", "version_id": None, "quote": "",
                                        "value": {"anchor": {"type": "skeleton", "node_ids": ["CHEMBL1"]}, "status": "matched", "step": step, "via": via,
                                                  "reason": "r", "matched_name": "m", "candidates": [], "checks": {}}})
    out = di.spot_check(ieng, 200, tmp_path / "s.csv")
    assert {k: v["sampled"] for k, v in out["layers"].items()} == {"hard_id": 1, "exact": 1, "stripped": 1, "merge_rule": 0}
    assert di.spot_check(ieng, 200, tmp_path / "t.csv")["layers"] == out["layers"] and (tmp_path / "s.csv").read_text(encoding="utf-8-sig") == (tmp_path / "t.csv").read_text(encoding="utf-8-sig")


def test_rule_merge_records_who_and_when_and_can_be_unmerged_without_deleting(ieng):
    from core_engine import drug_recheck as rc, inventory

    with ieng.begin() as conn:
        objects._upsert_object(conn, {"object_id": "drug:name:acetaminophen tablets", "kind": "drug", "id_scheme": "name", "id_value": "acetaminophen tablets", "name": "Acetaminophen tablets"})
        objects._upsert_object(conn, {"object_id": "drug:name:acetaminophen", "kind": "drug", "id_scheme": "name", "id_value": "acetaminophen", "name": "Acetaminophen"})
        objects._upsert_object(conn, {"object_id": "trial:nct:NCT00000002", "kind": "trial", "id_scheme": "nct", "id_value": "NCT00000002", "name": ""})
        for pred, val in (("trial.studies", [{"object_id": "drug:name:acetaminophen tablets", "name": "Acetaminophen tablets"}]),
                          ("trial.test_drugs", {"drugs": [{"object_id": "drug:name:acetaminophen", "name": "Acetaminophen"}], "arm_unknown": False})):
            objects.append_claim(conn, {"subject_id": "trial:nct:NCT00000002", "predicate": pred, "value": val, "method": "registry", "version_id": "v2", "quote": "x"})
    with pytest.raises(ValueError):
        rc.merge_by_rule(ieng, CFG, apply=True)  # 不写是谁不许执行
    dry = rc.merge_by_rule(ieng, CFG)
    assert dry["merge"] == 1 and dry["claims_added"] == 0
    assert rc.merge_by_rule(ieng, CFG, apply=True, by="执行人甲")["claims_added"] == 1
    with ieng.connect() as conn:
        v = conn.execute(text("SELECT value FROM atlas_claims WHERE subject_id='drug:name:acetaminophen tablets' AND predicate='drug.identity'")).scalar()
        assert v["step"] == "merge_rule" and v["by"] == "执行人甲" and v["at"] and v["rule"] == "strip_form_dose_exact"
    with ieng.begin() as conn:
        assert inventory._drugs_excluded(conn)["merged"] == 1
    out = rc.unmerge_rule(ieng, "执行人甲", "规则判错了", apply=True)
    assert out["rule_merges"] == 1 and out["claims_added"] == 1
    with ieng.begin() as conn:
        assert inventory._drugs_excluded(conn)["merged"] == 0  # 药数立刻恢复
        n = conn.execute(text("SELECT count(*) FROM atlas_claims WHERE subject_id='drug:name:acetaminophen tablets' AND predicate='drug.identity'")).scalar()
        assert n == 2  # 原来那条还在，只追加


def test_random_batch_is_seeded_not_the_first_n_and_spot_record_gates_the_tiers(tmp_path):
    items = [(f"drug:name:{i:03d}", i) for i in range(100)]
    a, b = di.random_batch(items, 10, 1), di.random_batch(items, 10, 1)
    assert a == b and a != items[:10] and di.random_batch(items, 10, 2) != a and len(di.random_batch(items, None, 1)) == 100
    f = tmp_path / "spot.jsonl"
    assert di.tiers_passed(f) == set()
    di.spot_record("exact", 200, 1, "甲", "g1", f)
    di.spot_record("stripped", 200, 3, "甲", "g1", f)
    assert di.tiers_passed(f) == {"exact"}  # 每层连错不超过 1 条才算过
    di.spot_record("stripped", 200, 0, "乙", "g1", f)
    assert di.tiers_passed(f) == {"exact", "stripped"}


def test_unpassed_tiers_write_candidates_instead_of_auto_links(ieng):
    with ieng.connect() as conn:
        idx = di.load_index(conn)
        drugs, _ = di.drugs_from_atlas(conn, CFG)
    res = di.resolve_many(drugs, idx, CFG)
    assert di.write_identity(ieng, res, passed={"hard_id"}) >= 1
    with ieng.connect() as conn:
        v = conn.execute(text("SELECT value FROM atlas_claims WHERE subject_id='drug:name:trastuzumab' AND predicate='drug.identity'")).scalar()
    assert v["status"] == "human" and v["step"] == "pending_spot_check"  # 整名全等的层抽检没过：只出候选


def test_revoke_gate_is_append_only_records_who_when_rule_and_screen_new_classifies(ieng):
    from core_engine import judgments as J

    with ieng.begin() as conn:
        for oid, name in (("drug:name:q21d", "q21d"), ("drug:name:0.02mg/kg", "0.02mg/kg"), ("drug:name:newdrugy", "newdrugy")):
            objects._upsert_object(conn, {"object_id": oid, "kind": "drug", "id_scheme": "name", "id_value": name, "name": name})
        td = [{"object_id": "drug:name:q21d", "name": "q21d"}]
        objects._upsert_object(conn, {"object_id": "trial:nct:NCT00000009", "kind": "trial", "id_scheme": "nct", "id_value": "NCT00000009", "name": ""})
        objects.append_claim(conn, {"subject_id": "trial:nct:NCT00000009", "predicate": "trial.drug_aliases", "method": "registry", "version_id": "v9", "quote": "x",
                                    "value": {"items": [{"drug": "drug:name:q21d", "name": "q21d", "other_names": ["Trastuzumab"]}]}})
        objects.append_claim(conn, {"subject_id": "trial:nct:NCT00000009", "predicate": "trial.test_drugs", "method": "registry", "version_id": "v9", "quote": "x",
                                    "value": {"drugs": [*td, {"object_id": "drug:name:0.02mg/kg", "name": "0.02mg/kg"}, {"object_id": "drug:name:newdrugy", "name": "newdrugy"}], "arm_unknown": False}})
        objects.append_claim(conn, {"subject_id": "drug:name:q21d", "predicate": "drug.identity", "method": "public_db", "version_id": None, "quote": "x",
                                    "value": {"anchor": {"type": "skeleton", "node_ids": ["CHEMBL2"]}, "status": "matched", "step": "alias_exact", "via": "alias",
                                              "reason": "r", "matched_name": "taxol", "candidates": [], "checks": {}}})
        for oid in ("drug:name:0.02mg/kg", "drug:name:newdrugy"):
            objects.append_claim(conn, {"subject_id": oid, "predicate": "drug.identity", "method": "registry", "version_id": None, "quote": "x",
                                        "value": {"anchor": {"type": "new"}, "status": "new", "step": "none", "reason": "r", "matched_name": "", "candidates": [], "checks": {}}})
    plan = di.screen_new(ieng)
    assert plan["classes_if_all"]["not_drug_name"] >= 1 and plan["classes_if_all"]["unchecked"] >= 1 and plan["claims_added"] == 0
    with pytest.raises(ValueError):
        di.screen_new(ieng, apply=True)  # 不写是谁不许执行
    done = di.screen_new(ieng, "执行人甲", apply=True, sample=2, seed=7)
    assert done["batch"] == 2 and done["claims_added"] == 2 and done["sample"] == 2
    dry = di.revoke_gate(ieng, CFG, "")
    assert dry["revoke"] == 1 and dry["by_layer"]["exact"] == 1 and dry["claims_added"] == 0
    out = di.revoke_gate(ieng, CFG, "执行人甲", apply=True)
    assert out["claims_added"] == 1
    with ieng.connect() as conn:
        rows = conn.execute(text("SELECT value FROM atlas_claims WHERE subject_id='drug:name:q21d' AND predicate='drug.identity' ORDER BY claim_id")).scalars().all()
    assert len(rows) == 2 and rows[0]["status"] == "matched"  # 原来那条还在
    v = rows[1]
    assert v["status"] == "human" and v["step"] == "gate" and v["by"] == "执行人甲" and v["at"] and v["rule"].startswith("drug_name_gate") and v["revoked_claim_id"]
    assert J.pending(kind="drug_link", engine=ieng)["counts"]["drug_link"] >= 1  # 进 drug_link 清单


def test_revoke_layer_refuses_without_a_failed_record_then_revokes_with_a_pointer_to_the_spot_check_line(ieng, tmp_path):
    f = tmp_path / "spot.jsonl"
    with pytest.raises(ValueError):
        di.revoke_layer(ieng, "exact", "甲", path=f)  # 没有记录：拒绝
    di.spot_record("exact", 200, 0, "AI", "g", f)
    with pytest.raises(ValueError):
        di.revoke_layer(ieng, "exact", "甲", path=f)  # 最近一次过了：拒绝
    di.spot_record("exact", 200, 15, "AI抽检员", "g", f)
    with ieng.begin() as conn:
        for oid, via in (("drug:name:trastuzumab", "alias"), ("drug:dev_code:SHRA1811", "code"), ("drug:dev_code:HRS7535", "alias")):
            objects.append_claim(conn, {"subject_id": oid, "predicate": "drug.identity", "method": "public_db", "version_id": None, "quote": "x",
                                        "value": {"anchor": {"type": "skeleton", "node_ids": ["CHEMBL2"]}, "status": "matched", "step": "alias_exact", "via": via,
                                                  "reason": "r", "matched_name": "m", "candidates": [], "checks": {}}})
    dry = di.revoke_layer(ieng, "exact", "", path=f)
    assert dry["existing_auto_links"] == 2 and dry["revoke"] == 2 and dry["claims_added"] == 0 and dry["failed_spot_check"]["line"] == 2
    with pytest.raises(ValueError):
        di.revoke_layer(ieng, "exact", "", apply=True, path=f)
    one = di.revoke_layer(ieng, "exact", "执行人甲", apply=True, sample=1, seed=3, path=f)
    assert one["revoke"] == 1 and one["claims_added"] == 1
    with ieng.connect() as conn:
        rows = conn.execute(text("SELECT subject_id, value FROM atlas_claims WHERE predicate='drug.identity' AND value->>'step'='spot_check_failed'")).all()
    assert len(rows) == 1 and rows[0][1]["spot_check"]["line"] == 2 and rows[0][1]["by"] == "执行人甲" and rows[0][1]["rule"] == "revoke-layer exact"
    assert "hard_id" not in di.tiers_passed(f) and di.last_records(f)["exact"]["pass"] is False
    from core_engine import judgments as J
    assert J.pending(kind="drug_link", engine=ieng)["counts"]["drug_link"] >= 1


def test_write_identity_follows_the_ledger_for_all_three_layers():
    i = {"status": "matched", "anchor": {"type": "skeleton"}, "via": "code", "step": "strong_id", "candidates": [], "matched_name": "m"}
    assert di.LAYER_OF_VIA["code"] == "hard_id" and di.LAYER_OF_VIA["alias"] == "exact" and di.LAYER_OF_VIA["alias_stripped"] == "stripped"
    assert di._pending_spot(i)["step"] == "pending_spot_check" and di._pending_spot(i)["status"] == "human"


def test_ledger_by_subclass_ai_pass_waits_for_teacher_three_fails_close_the_subclass_and_short_dev_codes_never_pass(tmp_path):
    f = tmp_path / "spot.jsonl"
    sc = "exact/own/drug_lib/plain"
    r1 = di.spot_record("exact", 200, 5, "AI", "g", f, subclass=sc)
    assert r1["attempt"] == 1 and di.subclass_states(f)[sc]["state"] == "failed" and di.eligible_subclasses(f) == set()
    r2 = di.spot_record("exact", 200, 1, "AI", "g", f, subclass=sc)
    assert r2["attempt"] == 2 and di.subclass_states(f)[sc]["state"] == "ai_pass_pending_teacher"
    assert di.eligible_subclasses(f) == {sc}  # AI 通过、待老师复看：先可以用
    assert "待老师复看" in di.audit_status(f)["subclasses"][sc]["text"] and di.audit_status(f)["summary"]["pending_teacher"] == 1
    di.spot_record("exact", 30, 0, "老师", "g", f, subclass=sc, by_kind="teacher")
    assert di.subclass_states(f)[sc]["state"] == "passed"
    di.spot_record("exact", 30, 4, "老师", "g", f, subclass=sc, by_kind="teacher")
    assert di.subclass_states(f)[sc]["state"] == "failed" and di.eligible_subclasses(f) == set()
    bad = "stripped/borrowed/ncit_protein/multi_text"
    for _ in range(3):
        di.spot_record("stripped", 200, 9, "AI", "g", f, subclass=bad)
    assert di.subclass_states(f)[bad]["state"] == "closed_manual" and di.subclass_states(f)[bad]["attempts"] == 3
    di.spot_record("dev_code", 200, 0, "AI", "g", f, subclass="dev_code/short")
    assert "dev_code/short" not in di.eligible_subclasses(f)
    assert di.last_records(f) == {}  # 小类的记录不算旧口径的大类记录


def test_screen_flips_code_like_names_and_strips_comparator_prefix():
    assert di.code_like("3SC009") and di.code_like("009-A1") and di.code_like("1278863A") and di.code_like("3804-250A")
    assert not di.code_like("0.5mg") and not di.code_like("5mg") and not di.code_like("standard of care")
    assert di.classify_name("009-A1", "name")[0] == "unsure" and di.classify_name("0.5 mg", "name")[0] == "not_drug_name"
    assert di.classify_name("Comparator: Pembrolizumab")[0] == "unchecked" and di.classify_name("Active Comparator: group 1")[0] == "not_drug_name"
    assert di.classify_name("对照：Docetaxel")[0] == "unchecked"


def test_relabel_screen_appends_only_and_restore_layer_undoes_revoke_layer(ieng, tmp_path):
    with ieng.begin() as conn:
        for oid, name in (("drug:name:3sc009", "3SC009"), ("drug:name:comparator pembro", "Comparator: Pembrolizumab"), ("drug:name:0.5 mg", "0.5 mg")):
            objects._upsert_object(conn, {"object_id": oid, "kind": "drug", "id_scheme": "name", "id_value": name.lower(), "name": name})
            objects.append_claim(conn, {"subject_id": oid, "predicate": "drug.name_check", "method": "registry", "version_id": None, "quote": name,
                                        "value": {"verdict": "not_drug_name", "by": "name_gate", "reason": "x", "gate": "g"}})
    dry = di.relabel_screen(ieng)
    assert dry["flip"] == 2 and dry["flip_to"] == {"unsure": 1, "unchecked": 1} and dry["claims_added"] == 0
    out = di.relabel_screen(ieng, "甲", apply=True, sample=1, seed=1)
    assert out["batch"] == 1 and out["claims_added"] == 1
    with ieng.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM atlas_claims WHERE predicate='drug.name_check'")).scalar() == 4  # 只追加
    f = tmp_path / "spot.jsonl"
    di.spot_record("exact", 200, 15, "AI", "g", f)
    with ieng.begin() as conn:
        objects.append_claim(conn, {"subject_id": "drug:name:trastuzumab", "predicate": "drug.identity", "method": "public_db", "version_id": None, "quote": "x",
                                    "value": {"anchor": {"type": "skeleton", "node_ids": ["CHEMBL2"]}, "status": "matched", "step": "alias_exact", "via": "alias",
                                              "reason": "r", "matched_name": "m", "candidates": [], "checks": {}}})
    assert di.revoke_layer(ieng, "exact", "甲", apply=True, path=f)["claims_added"] == 1
    back = di.restore_layer(ieng, "exact", "乙", apply=True)
    assert back["restore"] == 1 and back["claims_added"] == 1
    with ieng.connect() as conn:
        v = conn.execute(text("SELECT value FROM atlas_claims WHERE subject_id='drug:name:trastuzumab' AND predicate='drug.identity' ORDER BY claim_id DESC LIMIT 1")).scalar()
    assert v["status"] == "matched" and v["restored_by"] == "乙"


def test_unsure_counts_against_the_gate_and_a_supplement_replaces_the_same_attempt_without_a_new_round(tmp_path):
    f = tmp_path / "spot.jsonl"
    sc = "dev_code/corroborated"
    r1 = di.spot_record("dev_code", 200, 1, "AI", "g", f, subclass=sc)
    assert r1["pass"] and r1["unsure"] == 0 and di.subclass_states(f)[sc]["state"] == "ai_pass_pending_teacher"
    r2 = di.spot_record("dev_code", 200, 1, "AI", "g", f, subclass=sc, unsure=6, supplement=True)
    assert r2["attempt"] == 1 and r2["supplements"] == 1 and not r2["pass"]  # 补记不算新的一轮
    st = di.subclass_states(f)[sc]
    assert st["state"] == "failed" and st["attempts"] == 1 and st["fails"] == 1 and sc not in di.eligible_subclasses(f)
    r3 = di.spot_record("dev_code", 200, 0, "AI", "g", f, subclass=sc, unsure=1)
    assert r3["attempt"] == 2 and r3["pass"] and di.subclass_states(f)[sc]["state"] == "ai_pass_pending_teacher"
    with pytest.raises(ValueError):
        di.spot_record("exact", 200, 0, "AI", "g", f, subclass="exact/x", supplement=True)  # 没有记录没法补
    old = tmp_path / "old.jsonl"
    old.write_text(json.dumps({"layer": "exact", "subclass": "a/b", "sampled": 200, "wrong": 1, "pass": True, "by": "AI", "by_kind": "ai", "attempt": 1, "at": "t"}) + "\n", encoding="utf-8")
    assert di.subclass_states(old)["a/b"]["state"] == "ai_pass_pending_teacher"  # 旧记录没有 unsure 的按 0 读


def test_promote_eligible_writes_matched_with_audit_trail_only_for_eligible_subclasses_and_demote_goes_back(ieng, tmp_path):
    f = tmp_path / "spot.jsonl"
    with ieng.connect() as conn:
        idx = di.load_index(conn)
        drugs, trials_of = di.drugs_from_atlas(conn, CFG)
    res = di.resolve_many(drugs, idx, CFG)
    sub = res["drug:name:trastuzumab"]["identity"]["subclass"]
    assert di.promote_eligible(ieng, CFG, "", path=f)["to_promote"] == 0  # 没有过关的小类：什么都不转
    di.spot_record(sub.split("/")[0], 200, 1, "AI抽检员", "g", f, subclass=sub)
    dry = di.promote_eligible(ieng, CFG, "", path=f)
    assert dry["to_promote"] >= 1 and dry["claims_added"] == 0
    with pytest.raises(ValueError):
        di.promote_eligible(ieng, CFG, "", apply=True, path=f)
    out = di.promote_eligible(ieng, CFG, "执行人甲", apply=True, path=f)
    assert out["claims_added"] >= 1
    with ieng.connect() as conn:
        v = conn.execute(text("SELECT value FROM atlas_claims WHERE subject_id='drug:name:trastuzumab' AND predicate='drug.identity' ORDER BY claim_id DESC LIMIT 1")).scalar()
    assert v["status"] == "matched" and v["audit_state"] == "ai_pass_pending_teacher" and v["audit"]["subclass"] == sub and v["audit"]["ledger_line"] == 1
    assert v["by"] == "执行人甲" and v["at"] and v["rule"] == "promote-eligible"
    assert di.promote_eligible(ieng, CFG, "执行人甲", apply=True, path=f)["claims_added"] == 0  # 重复跑不涨行
    from core_engine import inventory

    with ieng.begin() as conn:
        lk = inventory._drug_linking(conn)
    assert lk["linked"] >= 1 and lk["linked_ai_pass_pending_teacher"] >= 1 and lk["linked_teacher_passed"] == 0 and "names_unchecked" in lk
    assert lk["linked_merge_rule"] == 0
    back = di.demote_subclass(ieng, sub, "乙", "测试撤回", apply=True)
    assert back["demote"] >= 1
    with ieng.connect() as conn:
        v2 = conn.execute(text("SELECT value FROM atlas_claims WHERE subject_id='drug:name:trastuzumab' AND predicate='drug.identity' ORDER BY claim_id DESC LIMIT 1")).scalar()
    assert v2["status"] == "human" and v2["step"] == "demoted" and v2["by"] == "乙" and v2["demotes_claim_id"]


def test_linked_merge_rule_counts_the_rule_merged_drugs_separately_and_linked_does_not_change(ieng):
    from core_engine import inventory

    with ieng.begin() as conn:
        objects.append_claim(conn, {"subject_id": "drug:name:newdrugx", "predicate": "drug.identity", "method": "registry", "version_id": None, "quote": "x",
                                    "value": {"anchor": {"type": "object", "object_id": "drug:name:trastuzumab"}, "status": "matched", "step": "merge_rule", "reason": "按规则并",
                                              "matched_name": "x", "candidates": [], "checks": {}}})
        lk = inventory._drug_linking(conn)
    assert lk["linked_merge_rule"] == 1 and lk["linked"] == 0  # linked 只数认到底图、ChEMBL、NCI 药的；页面把两个加起来
