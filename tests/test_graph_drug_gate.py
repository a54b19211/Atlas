"""建图药门（产品 12-02："不是药名的不进图，候选也不进"）和试验线去重：纯函数，不连库。"""
from core_engine import graph_build as gb

SKEL = {"CHEMBL1", "CHEMBL2"}


def ident(status, anchor):
    return {"value": {"status": status, "anchor": anchor}}


IDENTITY = {
    "auto": ident("matched", {"type": "skeleton", "node_ids": ["CHEMBL1"]}),          # 自动连（alias_exact）
    "auto2": ident("matched", {"type": "skeleton", "node_ids": ["DB9", "CHEMBL1"]}),   # 另一个写法连到同一个骨架药
    "reviewed": ident("matched", {"type": "skeleton", "node_ids": ["CHEMBL2"]}),      # 人核
    "cand": ident("human", {"type": "human"}),                                         # 候选，等人核
    "cand_skel": ident("human", {"type": "skeleton", "node_ids": ["CHEMBL1"]}),       # 候选却带了骨架锚点（预检问题乙）
    "new": ident("new", {"type": "new"}),
    "merged": ident("matched", {"type": "object", "object_id": "new"}),               # 按规则并到一个没认上的对象
    "merged_bad": ident("matched", {"type": "object", "object_id": "nd_gate"}),       # 并到的对象不是药名
    "nd_gate": ident("matched", {"type": "skeleton", "node_ids": ["CHEMBL2"]}),       # 认上了，但名字门判不是药名
    "nd_model": ident("matched", {"type": "skeleton", "node_ids": ["CHEMBL2"]}),      # 认上了，但只有模型判不是药名
}
NAME_CHECK = {
    "nd_gate": {"method": "registry", "value": {"verdict": "not_drug_name", "by": "name_gate"}},
    "nd_model": {"method": "model", "value": {"verdict": "not_drug_name", "by": "model"}},
    "auto": {"method": "registry", "value": {"verdict": "unchecked", "by": "name_gate"}},
    "reviewed": {"method": "model", "value": {"verdict": "drug_name", "by": "model"}},
}
NOT_DRUG = {s for s, r in NAME_CHECK.items() if gb.is_not_drug_name(r)}


def gate(oid):
    return gb.drug_gate(oid, IDENTITY, NAME_CHECK, NOT_DRUG, SKEL)


def test_only_effective_identity_enters():
    assert gate("auto") == ("CHEMBL1", "") and gate("reviewed") == ("CHEMBL2", "")
    assert gate("merged") == ("new", "")  # 按规则并：药点是并到的那个对象
    for oid in ("cand", "cand_skel", "new", "no_identity_at_all"):  # 候选、新药、没有认药说法：一个不进
        assert gate(oid) == (None, gb.GATE_NOT_LINKED), oid


def test_not_drug_name_never_enters_even_if_linked():
    assert NOT_DRUG == {"nd_gate", "nd_model"}  # unchecked、drug_name 不算
    assert gate("nd_gate") == (None, gb.GATE_NOT_DRUG)
    assert gate("nd_model") == (None, gb.GATE_NOT_DRUG_MODEL)  # 只有模型判、没人核的也不进（宁缺），单独计数
    assert gate("merged_bad") == (None, gb.GATE_MERGED_NOT_DRUG)


def test_resolve_identity_ignores_candidates_with_skeleton_anchor():
    assert gb.resolve_identity("cand_skel", IDENTITY, SKEL) == "cand_skel"
    assert gb.resolve_identity("auto2", IDENTITY, SKEL) == "CHEMBL1"
    assert gb.resolve_identity("merged_bad", IDENTITY, SKEL, not_drug=NOT_DRUG) is None


def test_tests_lines_are_deduplicated_and_gated():
    drug_key, gate_out = {}, {}
    for oid in [*IDENTITY, "no_identity_at_all"]:
        key, why = gate(oid)
        (drug_key.__setitem__(oid, key) if key else gate_out.__setitem__(oid, why))
    # 同一试验里 auto、auto2 都并到 CHEMBL1：只画一条；不是药名、候选的不画；没有对象的 ghost 交给出处门
    ends, why = gb.tests_ends(["auto", "auto2", "reviewed", "nd_model", "cand", "ghost"], drug_key, gate_out)
    assert ends == ["CHEMBL1", "CHEMBL2", "ghost"]
    assert why == {"TESTS 不画：不是药名（只有模型判，没人核）": 1, "TESTS 不画：认药没生效（新药、候选或没有认药说法）": 1}
    assert gb.tests_ends([], drug_key, gate_out) == ([], {})
