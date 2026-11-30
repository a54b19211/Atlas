"""core_engine/skeleton.py 的导入部分（M51-R2 到 R9）：节点编号和别名、边的出处、同名对、导入、核对、靶点查询、换版本。
数据库是临时测试库 atlas_test_<随机>（同 test_objects_reset.py，真库一行不碰）；数据是自己造的几行 parquet，不读真文件。"""
import json
from pathlib import Path

import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

from core_engine import skeleton

R = skeleton.load_rules()  # 用真的规则文件（props_drop、xref_fields 这些）
V029 = Path(__file__).resolve().parents[1] / "migration" / "versions" / "V029__skeleton.sql"


def test_node_rows_schemes_aliases_and_what_is_not_stored():
    drug, aliases = skeleton.node_row("drug", {"id": "CHEMBL1", "label": "DRG", "properties": {
        "name": "Trastuzumab", "type": "Antibody", "synonyms": ["Herceptin", "trastuzumab ", "HERCEPTIN"], "trade_names": ["Ogivri"],
        "source_ids": ["DB00072", "999"], "inchi_key": "K", "mol_image_base64": "x" * 100, "description": "d", "empty": None}}, R)
    assert (drug["id_scheme"], drug["id_value"], drug["node_type"]) == ("chembl", "CHEMBL1", "Antibody")
    assert drug["xrefs"] == {"source_ids": ["DB00072", "999"], "inchi_key": "K"}
    assert drug["props"] == {"description": "d"}  # 结构图不存、移到专门列的不重复放、空值不放
    assert [(a["alias_norm"], a["alias_kind"]) for a in aliases] == [("trastuzumab", "name"), ("herceptin", "synonym"), ("ogivri", "trade_name")]
    db, _ = skeleton.node_row("drug", {"id": "DRUGBANK:DB00072", "properties": {"name": "Trastuzumab"}}, R)
    assert (db["id_scheme"], db["id_value"], db["node_type"]) == ("drugbank", "DB00072", None)
    rx, _ = skeleton.node_row("drug", {"id": "RXNORM:123", "properties": {}}, R)
    assert (rx["id_scheme"], rx["name"]) == ("rxnorm", None)  # 没名字的名字留空
    gene, ga = skeleton.node_row("gene", {"id": "ENSG00000141736", "properties": {
        "symbol": "ERBB2", "name": "erb-b2 receptor tyrosine kinase 2", "synonyms": [{"label": "HER2", "source": "uniprot"}],
        "symbol_synonyms": [{"label": "HER-2", "source": "hgnc"}], "homologues": [{"big": 1}], "transcript_ids": ["T1"], "biotype": "protein_coding"}}, R)
    assert (gene["id_scheme"], gene["symbol"]) == ("ensembl", "ERBB2") and gene["props"] == {"biotype": "protein_coding"}  # 大块字段不存
    assert {(a["alias_norm"], a["alias_kind"], a["alias_source"]) for a in ga} >= {
        ("erbb2", "symbol", None), ("her2", "synonym", "uniprot"), ("her 2", "symbol_synonym", "hgnc")}
    ncbi, _ = skeleton.node_row("gene", {"id": "NCBIGene:100101629", "properties": {}}, R)
    assert (ncbi["id_scheme"], ncbi["id_value"], ncbi["symbol"]) == ("ncbigene", "100101629", None)  # 198 个 NCBI 基因号另记一种
    efo, _ = skeleton.node_row("disease", {"id": "EFO_0000274", "properties": {
        "name": "asthma", "xrefs": ["MESH:D001249"], "exact_synonyms": ["bronchial asthma"]}}, R)
    oba, oa = skeleton.node_row("disease", {"id": "OBA_0000001", "properties": {"name": "trait"}}, R)
    assert (efo["id_scheme"], efo["eligible_for_indication"], oba["eligible_for_indication"]) == ("efo", True, False)
    assert efo["xrefs"] == {"xrefs": ["MESH:D001249"]} and efo["props"] == {"exact_synonyms": ["bronchial asthma"]} and oa == []  # 疾病同义词不导别名
    pw, _ = skeleton.node_row("pathway", {"id": "REACT:R-HSA-1059683", "properties": {"name": "Interleukin-6 signaling", "species": "Homo sapiens"}}, R)
    assert (pw["id_scheme"], pw["id_value"]) == ("reactome", "R-HSA-1059683")  # 去掉 REACT: 前缀


def test_edge_rows_keep_the_provenance_as_given_and_never_invent_a_url():
    base = {"from": "CHEMBL1", "to": "ENSG1", "label": "DRG-GEN", "undirected": False}
    enzyme = skeleton.edge_row("drug_gene", {**base, "relation": "ENZYME", "properties": {
        "sources": {"direct": ["DRUG_BANK"], "indirect": []}, "source_urls": None,
        "relation_assertions": [{"source": "DRUG_BANK", "relation": "ENZYME"}], "relation_conflict": False}}, R)
    assert enzyme["is_target"] is False and enzyme["source_dbs"] == ["DRUG_BANK"] and enzyme["source_urls"] == [] and enzyme["mechanisms"] == []
    assert enzyme["conflict"] is False and enzyme["props"] == {"relation_assertions": [{"source": "DRUG_BANK", "relation": "ENZYME"}]}
    target = skeleton.edge_row("drug_gene", {**base, "relation": "INHIBITOR", "properties": {
        "sources": {"direct": ["OPEN_TARGETS"], "indirect": ["FDA"]}, "source_urls": ["http://x", ""], "mechanisms_of_action": ["EGFR inhibitor"],
        "relation_conflict": True}}, R)
    assert target["is_target"] is True and target["source_urls"] == ["http://x"] and target["mechanisms"] == ["EGFR inhibitor"]
    assert target["source_dbs_indirect"] == ["FDA"] and target["conflict"] is True
    parent = skeleton.edge_row("disease_disease", {"from": "EFO_1", "to": "EFO_2", "relation": "PARENT", "undirected": False,
                                                   "properties": {"sources": {"direct": ["OPEN_TARGETS"]}}}, R)
    assert (parent["src_id"], parent["dst_id"], parent["is_target"], parent["conflict"]) == ("EFO_1", "EFO_2", None, None)  # 方向原样


def drug(node_id, name, source_ids=None):
    return {"node_id": node_id, "name": name, "id_value": node_id.split(":")[-1], "xrefs": {"source_ids": source_ids} if source_ids else {}}


def test_same_drug_pairs_by_trimmed_case_insensitive_name_with_the_drugbank_id_check():
    drugs = [drug("CHEMBL1", "Trastuzumab", ["DB00072"]), drug("DRUGBANK:DB00072", " trastuzumab"),     # 同名、DB 号相同：paired
             drug("CHEMBL2", "Foo", ["DB00001"]), drug("DRUGBANK:DB00002", "FOO"),                     # 同名、DB 号不同：id_conflict
             drug("CHEMBL3", "Bar"), drug("DRUGBANK:DB00003", "Bar"),                                  # 没有可比的编号：paired
             drug("CHEMBL4", "Twin"), drug("CHEMBL5", "twin"), drug("DRUGBANK:DB00004", "Twin"),       # 对上两个：ambiguous
             drug("CHEMBL6", None), drug("DRUGBANK:DB00005", "Nameless")]                             # 没名字的不参加
    pairs, s = skeleton.same_drug_pairs(drugs)
    by = {(p["chembl_node_id"], p["drugbank_node_id"]): p["status"] for p in pairs}
    assert by == {("CHEMBL1", "DRUGBANK:DB00072"): "paired", ("CHEMBL2", "DRUGBANK:DB00002"): "id_conflict", ("CHEMBL3", "DRUGBANK:DB00003"): "paired",
                  ("CHEMBL4", "DRUGBANK:DB00004"): "ambiguous", ("CHEMBL5", "DRUGBANK:DB00004"): "ambiguous"}
    assert (s["paired"], s["id_conflict"], s["ambiguous_names"], s["paired_plus_conflict"], s["exact_name_pairs"]) == (2, 1, 1, 3, 1)


def write_toy(directory: Path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    directory.mkdir(parents=True, exist_ok=True)
    src = lambda *direct: {"direct": list(direct), "indirect": []}  # noqa: E731
    gene_nulls = {"symbol_synonyms": None, "name_synonyms": None, "xrefs": None}
    tables = {
        "drug": [{"id": "CHEMBL1", "label": "DRG", "properties": {"name": "Trastuzumab", "type": "Antibody", "synonyms": ["Herceptin"], "source_ids": ["DB00072"]}},
                 {"id": "DRUGBANK:DB00072", "label": "DRG", "properties": {"name": "Trastuzumab", "type": None, "synonyms": None, "source_ids": None}},
                 {"id": "CHEMBL2", "label": "DRG", "properties": {"name": "Statin", "type": "Small molecule", "synonyms": None, "source_ids": None}}],
        "gene": [{"id": "ENSG1", "label": "GEN", "properties": {"symbol": "ERBB2", "name": "erb-b2", "synonyms": [{"label": "HER2", "source": "uniprot"}], **gene_nulls}},
                 {"id": "ENSG2", "label": "GEN", "properties": {"symbol": "CYP3A4", "name": "cyp", "synonyms": None, **gene_nulls}}],
        "disease": [{"id": "EFO_1", "label": "DIS", "properties": {"name": "cancer", "xrefs": None, "exact_synonyms": None}},
                    {"id": "EFO_2", "label": "DIS", "properties": {"name": "breast cancer", "xrefs": None, "exact_synonyms": None}}],
        "pathway": [{"id": "REACT:R-HSA-1", "label": "PWY", "properties": {"name": "P", "species": "Homo sapiens"}}],
        "drug_gene": [{"from": "CHEMBL1", "to": "ENSG1", "label": "DRG-GEN", "relation": "TARGET", "undirected": False,
                       "properties": {"source_ids": None, "source_urls": ["http://u"], "mechanisms_of_action": ["erbB-2"], "sources": src("OPEN_TARGETS"), "relation_conflict": False}},
                      {"from": "DRUGBANK:DB00072", "to": "ENSG1", "label": "DRG-GEN", "relation": "INHIBITOR", "undirected": False,
                       "properties": {"source_ids": None, "source_urls": None, "mechanisms_of_action": None, "sources": src("DRUG_BANK"), "relation_conflict": False}},
                      {"from": "CHEMBL1", "to": "ENSG2", "label": "DRG-GEN", "relation": "ENZYME", "undirected": False,
                       "properties": {"source_ids": None, "source_urls": None, "mechanisms_of_action": None, "sources": src("DRUG_BANK"), "relation_conflict": False}}],
        "pathway_gene": [{"from": "REACT:R-HSA-1", "to": "ENSG1", "label": "PWY-GEN", "relation": "INTERACTS_WITH", "undirected": True, "properties": {"sources": src("OPEN_TARGETS")}}],
        "disease_disease": [{"from": "EFO_1", "to": "EFO_2", "label": "DIS-DIS", "relation": "PARENT", "undirected": False, "properties": {"sources": src("OPEN_TARGETS")}}],
        "drug_disease": [{"from": "CHEMBL1", "to": "EFO_2", "label": "DRG-DIS", "relation": "INDICATION", "undirected": True,
                          "properties": {"sources": src("DRUG_CENTRAL"), "relation_conflict": False, "reference_ids": ["NCT1"]}}],
    }
    for name, rows in tables.items():
        pq.write_table(pa.Table.from_pylist(rows), directory / f"{name}.parquet")
    (directory / "manifest.json").write_text(json.dumps({"downloaded_at": "2026-11-30T13:43:13+08:00", "files": []}), encoding="utf-8")


TOY_EXPECTED = {"nodes": {"drug": 3, "gene": 2, "disease": 2, "pathway": 1},
                "edges": {"drug_gene": 3, "pathway_gene": 1, "disease_disease": 1, "drug_disease": 1},
                "drug_gene_with_url": 1, "drug_gene_is_target_true": 2, "drug_gene_is_target_false": 1}


def toy_rules(version="3.2"):
    return {**R, "version": version, "expected": TOY_EXPECTED,
            "check": {"genes": ["ERBB2"], "drug_targets": {"Trastuzumab": ["ERBB2"]}, "paired_names": ["trastuzumab"]}}


@pytest.fixture
def sengine(engine):  # noqa: F811
    with engine.begin() as conn:
        conn.exec_driver_sql(V029.read_text(encoding="utf-8"))
    return engine


def test_import_check_targets_of_and_version_switch(sengine, tmp_path):
    write_toy(tmp_path / "d")
    got = skeleton.import_version(sengine, tmp_path / "d", toy_rules())
    vid = got["version_id"]
    assert got["nodes"] == TOY_EXPECTED["nodes"] and got["edges"] == TOY_EXPECTED["edges"] and got["same_drug"]["paired"] == 1
    with sengine.connect() as conn:
        assert conn.execute(text("SELECT status FROM atlas_skeleton_versions WHERE version_id=:v"), {"v": vid}).scalar() == "imported"
        assert conn.execute(text("SELECT count(*) FROM atlas_skel_same_drug WHERE version_id=:v"), {"v": vid}).scalar() == 1  # 同名对只在清单表，边表没有这种线
        assert conn.execute(text("SELECT count(*) FROM atlas_skel_edges WHERE version_id=:v AND src_id='CHEMBL1' AND dst_id='DRUGBANK:DB00072'"), {"v": vid}).scalar() == 0
    chk = skeleton.check(sengine, vid, toy_rules())
    assert chk["ok"] and chk["targets"] == {"Trastuzumab": ["ERBB2"]} and chk["drug_gene_source_db_empty"] == 0
    assert chk["drug_disease_by_relation"] == {"INDICATION": 1}
    with sengine.connect() as conn:
        t = skeleton.targets_of(conn, vid, "trastuzumab")
        assert {(x["drug_node"], x["symbol"], x["relation"], tuple(x["source_dbs"])) for x in t} == {
            ("CHEMBL1", "ERBB2", "TARGET", ("OPEN_TARGETS",)), ("DRUGBANK:DB00072", "ERBB2", "INHIBITOR", ("DRUG_BANK",))}  # 两个节点的边都返回，各带各的来源；酶不算靶点
        assert skeleton.targets_of(conn, vid, "HER2") == []  # HER2 是基因的别名，不是药
    bad = skeleton.check(sengine, vid, {**toy_rules(), "expected": {**TOY_EXPECTED, "nodes": {**TOY_EXPECTED["nodes"], "drug": 4}}})
    assert not bad["ok"] and not bad["hard"]["nodes"]  # 核对不过：不能切换
    # 切换：v1 active；v2 切换后 v1 变 previous；v3 切换后 v1 的行被删、记 retired
    v1 = vid
    assert skeleton.activate(sengine, v1)["active"] == v1
    ids = [v1]
    for ver in ("3.3", "3.4"):
        write_toy(tmp_path / ver)
        v = skeleton.import_version(sengine, tmp_path / ver, toy_rules(ver))["version_id"]
        skeleton.check(sengine, v, toy_rules(ver))
        skeleton.activate(sengine, v)
        ids.append(v)
    with sengine.connect() as conn:
        st = dict(conn.execute(text("SELECT version_id, status FROM atlas_skeleton_versions")).all())
        left = conn.execute(text("SELECT count(*) FROM atlas_skel_nodes WHERE version_id=:v"), {"v": v1}).scalar()
    assert st == {ids[0]: "retired", ids[1]: "previous", ids[2]: "active"} and left == 0
    with pytest.raises(RuntimeError):  # 在用的版本不重导
        skeleton.import_version(sengine, tmp_path / "3.4", toy_rules("3.4"))


def test_a_not_ready_version_cannot_be_activated_and_a_failed_import_leaves_no_half_version(sengine, tmp_path):
    write_toy(tmp_path / "d")
    v = skeleton.import_version(sengine, tmp_path / "d", toy_rules())["version_id"]
    with pytest.raises(ValueError):  # 还没核对通过（imported）的不许切换
        skeleton.activate(sengine, v)
    (tmp_path / "d" / "drug_disease.parquet").write_bytes(b"not a parquet file")
    with pytest.raises(Exception):
        skeleton.import_version(sengine, tmp_path / "d", toy_rules())  # 重导失败：整体回滚，原来 imported 的那份还在
    with sengine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM atlas_skeleton_versions")).scalar() == 1
        assert conn.execute(text("SELECT count(*) FROM atlas_skel_nodes")).scalar() == 8
