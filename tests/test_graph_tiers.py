"""底图版本记录、线的来路五档、同靶点只用带出处的靶点线（设计《10》）：纯函数和假数据，不连库、不连图。"""
import csv

from core_engine import graph_build as gb
from core_engine import graph_query as gq


def test_tier_of_five_levels():
    assert [gb.tier_of(s) for s in ("reviewed", "licensed", "registry", "public_db", "model")] == \
        ["人核过", "授权数据", "官方栏目原样", "公开库收录", "模型或规则判定"]
    assert gb.tier_of("", "structure") == "模型或规则判定"  # 同名对：我们按名字配的结构线
    assert gb.tier_of("something_else") == "模型或规则判定"  # 认不出的来路宁缺


def test_every_line_carries_tier_and_candidates_are_not_drawn(tmp_path):
    out = gb.new_out(tmp_path)
    out.node("node_gene.csv", "Gene", "G1", name="g")
    out.node("node_drug_outside.csv", "Drug", "drug:x", name="x")
    out.node("node_drug_skeleton.csv", "Drug", "CHEMBL1", name="c")
    assert out.rel("rel_TARGETS.csv", "CHEMBL1", "G1", "public_db", "skel:1:7", "2026-09-09", start_label="Drug", end_label="Gene")
    assert out.rel("rel_TARGETS.csv", "drug:x", "G1", "registry", "claim:1", "", start_label="Drug", end_label="Gene")
    assert not out.rel("rel_TARGETS.csv", "drug:x", "G1", "model", "claim:2", "", start_label="Drug", end_label="Gene")
    assert out.rel("rel_SAME_DRUG_IN_SKELETON.csv", "CHEMBL1", "CHEMBL1", "", "atlas_skel_same_drug:1:a|b", "", line_kind="structure")
    out.close()
    rows = list(csv.DictReader((tmp_path / "rel_TARGETS.csv").open(encoding="utf-8")))
    assert [(r["source_kind"], r["tier"]) for r in rows] == [("public_db", "公开库收录"), ("registry", "官方栏目原样")]
    assert out.by_rule["TARGETS 不画：来路是模型或规则判定（只是候选）"] == 1
    assert dict(out.tiers["TARGETS"]) == {"公开库收录": 1, "官方栏目原样": 1}
    assert dict(out.tiers["SAME_DRUG_IN_SKELETON"]) == {"模型或规则判定": 1}


def test_skeleton_record_has_version_scope_and_back_ref():
    manifest = {"files": [{"name": "drug.parquet", "md5": "aa", "md5_ok": True}, {"name": "drug_gene.parquet", "md5": "bb", "md5_ok": True}]}
    back = gb.skeleton_back_ref("OptimusKG 3.2", 1, "drug_gene", 1923, "CHEMBL1197", "ENSG00000136531", "BLOCKER", ["OPEN_TARGETS"])
    assert back == {"ref": "skel:1:1923", "底图": "OptimusKG 3.2", "原始文件": "drug_gene.parquet",
                    "原始标识": {"from": "CHEMBL1197", "to": "ENSG00000136531", "relation": "BLOCKER"}, "来源库": ["OPEN_TARGETS"]}
    rec = gb.skeleton_record("OptimusKG 3.2", 1, "doi:x", "2026-09-09", manifest, {"药": 1}, {"药打哪个靶点": 2}, back)
    assert rec["发布日"] == "2026-09-09" and rec["校验都对"] and rec["文件校验"] == {"drug.parquet": "aa", "drug_gene.parquet": "bb"}
    assert rec["范围"] == {"四类点": {"药": 1}, "四类线": {"药打哪个靶点": 2}} and rec["点回底图的一条线"]["ref"] == "skel:1:1923"
    manifest["files"][1]["md5_ok"] = False
    assert not gb.skeleton_record("x", 1, "", "", manifest, {}, {}, None)["校验都对"]
    assert not gb.skeleton_record("x", 1, "", "", None, {}, {}, None)["校验都对"]  # 没有清单不算核过


def _fake_graph(monkeypatch, own_steps, peer_rows):
    info = {"build_id": 1, "built_at": "2026-12-03", "skeleton": "OptimusKG 3.2", "skeleton_license": "CC BY-NC-SA 4.0", "not_connected": []}
    monkeypatch.setattr(gq, "graph_info", lambda engine, build_id=None: info)
    monkeypatch.setattr(gq, "resolve_drug", lambda engine, info, ref: [{"key": ref, "name": ref}])

    def read(cypher, params=None, **_):
        if "(d:Drug)-[rt:TARGETS]" in cypher:
            return [{"gene": "ENSG1", "symbol": "PDCD1", "step": s} for s in own_steps]
        if "<-[rp:TARGETS]-" in cypher:
            return peer_rows
        if "SAME_DRUG_IN_SKELETON" in cypher:
            return [{"key": k, "partners": []} for k in params["ks"]]
        return []

    monkeypatch.setattr(gq, "read", read)


def peer(key, source_kind, ref="claim:9", tier=None, origin="skeleton"):
    return {"gene": "ENSG1", "symbol": "PDCD1", "peer": key, "name": key, "origin": origin,
            "step": {"source_kind": source_kind, "ref": ref, **({"tier": tier} if tier else {})}}


def test_same_target_list_uses_only_lines_with_provenance(monkeypatch):
    rows = [peer("CHEMBL2", "public_db", "skel:1:5", "公开库收录"), peer("drug:model_only", "model", origin="outside"),
            peer("drug:no_ref", "registry", ref="", origin="outside"), peer("drug:nci", "registry", tier="官方栏目原样", origin="outside")]
    _fake_graph(monkeypatch, [{"source_kind": "public_db", "tier": "公开库收录", "ref": "skel:1:1"}], rows)
    res = gq.peers(None, "CHEMBL1")
    assert res["target_status"] == "known"
    assert sorted(p["peer"] for p in res["peers"]) == ["CHEMBL2", "drug:nci"]  # 模型判的、没出处的都不进同靶点清单
    assert {p["nature"] for p in res["peers"]} == {"线索"}  # 同靶点清单每行标"线索"


def test_outside_drug_without_provenanced_target_is_target_unknown(monkeypatch):
    # 骨架外的药只有一条模型判的靶点线：靶点未知，不出同行
    _fake_graph(monkeypatch, [{"source_kind": "model", "tier": "模型或规则判定", "ref": "claim:3"}], [peer("CHEMBL2", "public_db", "skel:1:5")])
    res = gq.peers(None, "drug:outside")
    assert res["target_status"] == "unknown" and res["peers"] == [] and res["note"].startswith("靶点未知")
    assert gq.usable_target({"source_kind": "public_db", "ref": "skel:1:1"}) and not gq.usable_target(None)
