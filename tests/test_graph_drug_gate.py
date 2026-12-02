"""建图药门（终版口径：明确排除 / 暂缓进图 / 不建成一个药；候选、新药不进）和试验线去重：纯函数，不连库。"""
from core_engine import graph_build as gb

SKEL = {"CHEMBL1", "CHEMBL2"}


def ident(status, anchor, step=None):
    return {"value": {"status": status, "anchor": anchor, **({"step": step} if step else {})}}


def nc(by, method="registry", reason=""):
    return {"method": method, "value": {"verdict": "not_drug_name", "by": by, "reason": reason}}


IDENTITY = {
    "auto": ident("matched", {"type": "skeleton", "node_ids": ["CHEMBL1"]}, "alias_exact"),       # 自动连
    "auto2": ident("matched", {"type": "skeleton", "node_ids": ["DB9", "CHEMBL1"]}, "alias_exact"),  # 另一个写法连到同一个骨架药
    "reviewed": ident("matched", {"type": "skeleton", "node_ids": ["CHEMBL2"]}, "review"),      # 人核
    "cand": ident("human", {"type": "human"}),                                                  # 候选
    "cand_skel": ident("human", {"type": "skeleton", "node_ids": ["CHEMBL1"]}),                # 候选带骨架锚点（预检问题乙）
    "new": ident("new", {"type": "new"}),
    "merged": ident("matched", {"type": "object", "object_id": "new"}, "merge_rule"),          # 并到没认上的对象：它是药点
    "merged_cand": ident("matched", {"type": "object", "object_id": "cand"}, "merge_rule"),    # 并到候选：暂缓
    "merged_bad": ident("matched", {"type": "object", "object_id": "nd_gate"}, "merge_rule"),  # 并到被挡的对象
    "nd_gate": ident("matched", {"type": "skeleton", "node_ids": ["CHEMBL2"]}, "alias_exact"),
    "exendin": ident("matched", {"type": "skeleton", "node_ids": ["CHEMBL2"]}, "alias_exact"),  # 模型判不是药名，认药整名对上：照常进图
    "onradivir_tablet": ident("matched", {"type": "object", "object_id": "auto"}, "merge_rule"),  # 模型判，认药只靠规则归并：暂缓
}
NAME_CHECK = {
    "nd_gate": nc("name_gate", reason="药类名，不是一个具体的药"),
    "exendin": nc("model", "model"),
    "onradivir_tablet": nc("model", "model"),
    "auto": {"method": "registry", "value": {"verdict": "unchecked", "by": "name_gate"}},
}
NOT_DRUG = {s for s, r in NAME_CHECK.items() if gb.blocks_graph(r, IDENTITY.get(s))}


def gate(oid, name=""):
    return gb.drug_gate(oid, IDENTITY, NAME_CHECK, NOT_DRUG, SKEL, name=name)


def test_only_effective_identity_enters():
    assert gate("auto") == ("CHEMBL1", "") and gate("reviewed") == ("CHEMBL2", "")
    assert gate("merged") == ("new", "")  # 按规则并：药点是并到的那个对象
    assert gate("merged_cand") == (None, gb.GATE_MERGED_CANDIDATE)  # 并到的对象还是候选：暂缓
    for oid in ("cand", "cand_skel", "new", "no_identity_at_all"):
        assert gate(oid) == (None, gb.GATE_NOT_LINKED), oid


def test_nine_conflicts_follow_identity_basis():
    assert NOT_DRUG == {"nd_gate", "onradivir_tablet"}
    assert gate("exendin") == ("CHEMBL2", "")  # 模型判的不当结论；认药整名对上：照常进图
    assert gate("onradivir_tablet", "Onradivir tablet") == (None, gb.GATE_DEFER_RULE_MERGE)  # 只靠规则归并：待核暂缓
    assert gate("nd_gate", "SSRIs/SNRIs") == (None, gb.GATE_EXCLUDE_OF["药类名"])
    assert gate("merged_bad") == (None, gb.GATE_MERGED_NOT_DRUG)


def test_not_drug_kinds():
    lex = {"ezetimibe", "lenvatinib", "tislelizumab"}
    k = lambda name, claim, ident=None: gb.not_drug_kind(name, claim, ident, lex)  # noqa: E731
    gate_ = lambda reason: nc("name_gate", reason=reason)  # noqa: E731
    assert k("200mg", gate_("只是剂量、给药方式或剂型")) == gb.GATE_EXCLUDE_OF["只是剂量"]
    assert k("q3w", gate_("给药计划写法")) == gb.GATE_EXCLUDE_OF["只是剂量"]
    assert k("Dose Level 1", gate_("组别或阶段的标签")) == gb.GATE_EXCLUDE_OF["组别"]
    assert k("BCL-2 inhibitors", gate_("药类名，不是一个具体的药")) == gb.GATE_EXCLUDE_OF["药类名"]
    assert k("Standard care arm", gate_("对照、标准治疗或方案的说法")) == gb.GATE_EXCLUDE_OF["对照、标准治疗"]
    assert k("M69TEST x", nc("m69-acceptance", "reviewed")) == gb.GATE_TEST and k("placebo", nc("short_list")) == gb.GATE_SHORT_LIST
    # 可能带研发编号、成分缩写：待核，不算明确排除
    assert k("52364 30 mg", gate_("只是剂量、给药方式或剂型")) == gb.GATE_DEFER_CODE
    assert k("C. propionate - Corticosteroid 1", gate_("药类名，不是一个具体的药")) == gb.GATE_DEFER_CODE
    assert k("Cizutamig will be dosed according to the protocol.", gate_("对照、标准治疗或方案的说法")) == gb.GATE_DEFER_CODE  # 通用名词尾
    assert k("Group 1 HCQ", gate_("组别或阶段的标签")) == gb.GATE_DEFER_CODE  # 组别里夹着成分缩写
    assert k("KRAS mutation inhibitor", gate_("药类名，不是一个具体的药")) == gb.GATE_EXCLUDE_OF["药类名"]  # 药类里的大写是靶点，照排除
    # 整句夹着具体药名：不建成一个药
    assert k("ezetimibe compared to high-intensity statin", gate_("药类名，不是一个具体的药")) == gb.GATE_WHOLE_SENTENCE
    assert k("Lenvatinib combined with Tislelizumab", nc("model", "model")) == gb.GATE_WHOLE_SENTENCE
    # 模型判的：名字落进明确排除的才排除，其余（陌生、带剂型、查不到）待核
    assert k("Standard of care chemotherapy", nc("model", "model")) == gb.GATE_EXCLUDE_OF["对照、标准治疗"]
    assert k("Xiaoyao San granules", nc("model", "model")) == gb.GATE_DEFER_MODEL
    assert k("Onradivir tablet", nc("model", "model"), IDENTITY["onradivir_tablet"]) == gb.GATE_DEFER_RULE_MERGE


def test_gate_summary_reports_classes_separately():
    gate_out = {"a": gb.GATE_EXCLUDE_OF["组别"], "b": gb.GATE_DEFER_CODE, "c": gb.GATE_WHOLE_SENTENCE, "d": gb.GATE_NOT_LINKED,
                "e": gb.GATE_MERGED_CANDIDATE}
    s = gb.gate_summary(gate_out, {"x": "CHEMBL1"})
    assert s["进图的药对象"] == 1
    assert s["不进图"] == {"明确排除": 1, "暂缓进图": 2, "不建成一个药": 1, "其余（认药没生效、并到的对象被挡）": 1}


def test_resolve_identity_ignores_candidates_with_skeleton_anchor():
    assert gb.resolve_identity("cand_skel", IDENTITY, SKEL) == "cand_skel"
    assert gb.resolve_identity("auto2", IDENTITY, SKEL) == "CHEMBL1"
    assert gb.resolve_identity("merged_bad", IDENTITY, SKEL, not_drug=NOT_DRUG) is None


def test_tests_lines_are_deduplicated_and_gated():
    drug_key, gate_out = {}, {}
    for oid in [*IDENTITY, "no_identity_at_all"]:
        key, why = gate(oid)
        (drug_key.__setitem__(oid, key) if key else gate_out.__setitem__(oid, why))
    # 同一试验里 auto、auto2 都并到 CHEMBL1：只画一条；被挡的、候选的不画；没有对象的 ghost 交给出处门
    ends, why = gb.tests_ends(["auto", "auto2", "reviewed", "onradivir_tablet", "cand", "ghost"], drug_key, gate_out)
    assert ends == ["CHEMBL1", "CHEMBL2", "ghost"]
    assert why == {"TESTS 不画：" + gb.GATE_DEFER_RULE_MERGE.removeprefix("药不进图："): 1,
                   "TESTS 不画：认药没生效（新药、候选或没有认药说法）": 1}
    assert gb.tests_ends([], drug_key, gate_out) == ([], {})
