"""disambiguation/drug_flow.py（M52）：代号认法、六步里的强编号和别名精确、"已核实才自动认"的门、对得上检查、关着的三步。纯函数，不连库。"""
from core_engine.drug_identity import load_config
from disambiguation import drug_flow
from disambiguation.drug_flow import DrugIndex, code_of, resolve_one

CFG = load_config()


def make_index() -> DrugIndex:
    idx = DrugIndex(skeleton={"name": "OptimusKG", "version": "3.2"})
    idx.skel_ids.update({"CHEMBL1": "CHEMBL1", "CHEMBL2": "CHEMBL2", "DRUGBANK:DB00072": "DRUGBANK:DB00072", "DB00072": "DRUGBANK:DB00072"})
    idx.skel_names.update({"shr a1811": {"CHEMBL1"}, "trastuzumab": {"CHEMBL2", "DRUGBANK:DB00072"}, "herceptin": {"CHEMBL2"},
                           "twin": {"CHEMBL7", "CHEMBL8"}})
    idx.skel_compact["SHRA1811"] = {"CHEMBL1"}
    idx.pairs.update({"CHEMBL2": ("CHEMBL2", ["CHEMBL2", "DRUGBANK:DB00072"]), "DRUGBANK:DB00072": ("CHEMBL2", ["CHEMBL2", "DRUGBANK:DB00072"])})
    idx.ncit_names.update({"apatinib": {"C152237"}, "rivoceranib": {"C152237"}, "gc101": {"C777"}, "trastuzumab": {"C1647"}})
    idx.ncit_compact["GC101"] = {"C777"}
    idx.ncit_info.update({"C152237": {"name": "Rivoceranib", "definition": "A VEGFR2 inhibitor", "parents": ["VEGFR2 Inhibitor"], "semantic": ["Pharmacologic Substance"]},
                          "C777": {"name": "GC101", "definition": "Autologous tumor infiltrating lymphocytes for cancer", "parents": ["Cell Therapy"], "semantic": ["Pharmacologic Substance"]}})
    idx.ncit_info["C1647"] = {"name": "Trastuzumab", "definition": "", "parents": [], "semantic": ["Pharmacologic Substance", "Immunologic Factor"]}
    idx.legacy["skb571"] = [{"dict_id": 5, "name": "SKB571"}]
    return idx


def run(name, ctx=None, idx=None, scheme=None):
    code = code_of(name)
    obj = {"object_id": "drug:x:" + name, "name": name, "id_scheme": scheme or ("dev_code" if code else "name"), "id_value": code or name.lower()}
    return resolve_one(obj, ctx or {"aliases": [], "tumor": None, "text": name}, idx or make_index(), CFG)


def test_code_of_cases():
    assert code_of("SHR-A1811") == code_of("SHR A1811") == code_of("SHRA1811") == code_of("SHR- A1811") == "SHRA1811"
    assert code_of("HMPL-306 Regimen") == "HMPL306" and code_of("ICP-488 Tablets") == "ICP488"
    assert code_of("Vitamin D 3000") == "" and code_of("COVID-19 Vaccine (Vero Cell), Inactivated") == "" and code_of("H31022111") == ""
    assert code_of("Trastuzumab") == "" and code_of("anti-CD19 CAR-T cells") == ""


def test_four_spellings_of_shr_a1811_are_one_skeleton_drug():
    anchors = {run(n)["identity"]["anchor"]["node_ids"][0] for n in ("SHR-A1811", "SHR A1811", "SHRA1811", "SHR- A1811")}
    assert anchors == {"CHEMBL1"}
    r = run("SHR-A1811")
    assert r["identity"]["status"] == "matched" and r["method"] == "public_db" and r["identity"]["anchor"]["version"] == "3.2"


def test_codes_not_in_any_library_are_new_and_distinct_and_never_use_the_vector_steps():
    assert not any(drug_flow.SWITCHES.values())  # 向量、精排、模型三步关着
    for n in ("HRS-7535", "HRS9531", "HRS-9190"):
        r = run(n)
        assert r["identity"]["status"] == "new" and r["identity"]["anchor"] == {"type": "new"}
    assert len({code_of(n) for n in ("HRS-7535", "HRS9531", "HRS-9190")}) == 3
    assert "关着" in dict(run("HRS-7535")["step_log"])["step4_6"]


def test_the_gate_one_hit_matches_two_hits_go_to_a_person_and_unverified_legacy_is_only_a_candidate():
    pair = run("Trastuzumab")  # 骨架同名对的两个节点算一个药；NCI 里也有，取靠前的库（骨架）
    assert pair["identity"]["status"] == "matched" and pair["identity"]["anchor"]["node_ids"] == ["CHEMBL2", "DRUGBANK:DB00072"]
    assert pair["identity"]["also"] == ["ncit:C1647"]
    twin = run("twin")  # 同一个库里对上两个不同的药：转人工
    assert twin["identity"]["status"] == "human" and {c["why_not_auto"] for c in twin["identity"]["candidates"]} == {"ambiguous"}
    legacy = run("SKB571")  # 旧字典里没核实的：不自动认，只当候选
    assert legacy["identity"]["status"] == "new" and legacy["identity"]["candidates"][0]["why_not_auto"] == "legacy"


def test_two_names_of_one_nci_concept_get_the_same_anchor():
    a, b = run("Apatinib")["identity"]["anchor"], run("Rivoceranib")["identity"]["anchor"]
    assert a == b == {"type": "ncit", "code": "C152237"}


def test_alias_column_pairs_between_our_own_objects_are_candidates_only_never_auto_linked():
    idx = DrugIndex()
    idx.own["xyz 1"] = [("drug:dev_code:XYZ1", "name"), ("drug:name:abc", "alias")]
    obj = {"object_id": "drug:name:zzz", "name": "xyz 1", "id_scheme": "name", "id_value": "xyz 1"}
    r = resolve_one(obj, {"aliases": [], "tumor": None, "text": ""}, idx, CFG)
    assert r["identity"]["status"] == "new" and r["identity"]["anchor"] == {"type": "new"} and r["identity"]["step"] == "alias_pair"
    assert set(r["identity"]["paired_with"]) == {"drug:dev_code:XYZ1", "drug:name:abc"}  # 只记候选，不再指向编号最小的那个


def test_match_check_rejects_a_colliding_code_but_does_not_block_when_the_trial_has_no_disease_code():
    gc = {"aliases": [], "tumor": False, "text": "GC101 AAV9 gene therapy spinal muscular atrophy"}
    r = run("GC101", gc)
    assert r["identity"]["status"] == "rejected_by_check" and r["identity"]["checks"]["tumor_class"] == "fail"
    assert r["identity"]["candidates"][0]["why_not_auto"] == "check_failed" and r["identity"]["anchor"] == {"type": "new"}
    unknown = run("GC101", {"aliases": [], "tumor": None, "text": "GC101"})  # 试验没有适应症编号：这一道记 na，不拦
    assert unknown["identity"]["status"] == "matched" and unknown["identity"]["checks"]["tumor_class"] == "na"
    tumor = run("GC101", {"aliases": [], "tumor": True, "text": "GC101 TIL cells"})
    assert tumor["identity"]["status"] == "matched"


def test_tumor_of():
    assert drug_flow.tumor_of(["D1"], ["D009369"], "", CFG) is True
    assert drug_flow.tumor_of(["D1"], [], "", CFG) is False
    assert drug_flow.tumor_of([], [], "Advanced Solid Tumor", CFG) is True and drug_flow.tumor_of([], [], "Healthy", CFG) is None


def test_library_side_aliases_are_read_leniently_but_the_query_side_is_not():
    assert code_of("Shr a1811") == "" and code_of("Shr a1811", lenient=True) == "SHRA1811"  # 骨架别名里写的是 Shr a1811


def test_a_chembl_node_plus_rxnorm_ingredient_nodes_are_only_a_merge_candidate_and_go_to_the_review_list():
    idx = make_index()
    idx.skel_names["paclitaxel"] = {"CHEMBL428647", "RXNORM:56946"}  # 骨架里 Paclitaxel 有两个节点，M51 的同名对没有配 RxNorm
    r = run("Paclitaxel", idx=idx)
    i = r["identity"]
    assert i["status"] == "human" and i["anchor"] == {"type": "human"}  # 不自动连
    assert i["merge_candidate"]["rule"] == "rxnorm_ingredient" and i["merge_candidate"]["nodes"] == ["CHEMBL428647", "RXNORM:56946"]
    assert {c["why_not_auto"] for c in i["candidates"]} == {"merge_candidate"}
    idx.skel_names["twin2"] = {"CHEMBL1", "CHEMBL2", "RXNORM:9"}
    t = run("twin2", idx=idx)["identity"]
    assert t["status"] == "human" and "merge_candidate" not in t and {c["why_not_auto"] for c in t["candidates"]} == {"ambiguous"}


def test_dosage_form_words_and_salts_are_stripped_only_when_the_direct_lookup_fails():
    idx = make_index()
    idx.skel_names["mitoxantrone hydrochloride"] = {"CHEMBL1417019"}
    idx.skel_names["mitoxantrone"] = {"CHEMBL58"}
    r = run("Mitoxantrone Hydrochloride Liposome", idx=idx)  # 去掉 Liposome 后对上 Mitoxantrone Hydrochloride（先不去盐）
    assert r["identity"]["anchor"]["node_ids"] == ["CHEMBL1417019"] and "去掉" in r["identity"]["reason"]
    idx.skel_names["huperzine a"] = {"CHEMBL0"}
    assert run("Huperzine A Controlled-Release Tablets", idx=idx)["identity"]["anchor"]["node_ids"] == ["CHEMBL0"]
    assert run("Meloxicam Nanocrystal Injection", idx=idx)["identity"]["status"] == "new"  # 骨架里没有就是没有
    direct = run("Trastuzumab", idx=make_index())
    assert direct["identity"]["reason"].find("去掉") < 0  # 直接对上的不退这一步
    assert drug_flow.strip_forms("Dexmedetomidine hydrochloride Microneedles", CFG, CFG["salt_words"]) == "Dexmedetomidine"


def test_two_chembl_nodes_that_differ_only_by_anhydrous_hydrate_or_salt_are_a_candidate_not_one_drug():
    idx = make_index()
    idx.skel_names["docetaxel"] = {"CHEMBL3545252", "CHEMBL92"}
    idx.skel_name.update({"CHEMBL3545252": "DOCETAXEL", "CHEMBL92": "DOCETAXEL ANHYDROUS"})
    i = run("Docetaxel", idx=idx)["identity"]
    assert i["status"] == "human" and i["merge_candidate"]["rule"] == "hydrate_or_salt"
    assert i["merge_candidate"]["main"] == "CHEMBL3545252" and i["merge_candidate"]["names"] == ["DOCETAXEL", "DOCETAXEL ANHYDROUS"]
    idx.skel_names["cabo"] = {"CHEMBL10", "CHEMBL11"}  # 两个名字不是只差这类词：普通转人工，没有合并候选
    idx.skel_name.update({"CHEMBL10": "CABOZANTINIB", "CHEMBL11": "CABOZANTINIB MALATE X"})
    c = run("cabo", idx=idx)["identity"]
    assert c["status"] == "human" and "merge_candidate" not in c


def test_salt_stripped_exact_name_is_the_second_automatic_rule_and_records_how_it_matched():
    idx = make_index()
    idx.skel_names["imatinib"] = {"CHEMBL941"}
    r = run("Imatinib Mesylate", idx=idx)["identity"]
    assert r["status"] == "matched" and r["via"] == "alias_stripped" and r["salt"] == ["mesylate"]  # 去掉成盐写法后与别名全等：自动连，来路记 alias_stripped
    assert run("Trastuzumab", idx=make_index())["identity"]["via"] == "alias"


def test_dosage_form_is_recorded_on_the_identity_and_never_changes_the_name_or_the_molecule():
    idx = make_index()
    idx.skel_names["doxorubicin"] = {"CHEMBL53463"}
    idx.skel_names["trastuzumab deruxtecan"] = {"CHEMBLADC"}
    r = run("Pegylated Liposomal Doxorubicin", idx=idx)
    assert r["identity"]["anchor"]["node_ids"] == ["CHEMBL53463"] and r["identity"]["dosage_form"] == ["pegylated liposomal"]
    assert r["identity"]["step"] == "alias_exact" and "去掉" in r["identity"]["reason"]
    assert drug_flow.strip_forms("Pegylated Interferon", CFG, CFG["salt_words"]) == ""  # pegylated 只在后面紧跟脂质体时才去
    assert drug_flow.strip_forms("Filgrastim pegol", CFG, CFG["salt_words"]) == ""  # pegol 会改变分子，不收
    assert drug_flow.strip_forms("Trastuzumab deruxtecan", CFG, CFG["salt_words"]) == ""  # 偶联药后缀不收
    assert drug_flow.strip_forms_detail("Mitoxantrone Hydrochloride Liposome", CFG, CFG["salt_words"]) == ("Mitoxantrone", ["liposome"], ["hydrochloride"])
    assert not {"vedotin", "deruxtecan", "pegol", "pegylated", "lutetium"} & set(CFG["form_tail_words"] + CFG["form_head_words"] + CFG["salt_words"])


# ── 名字门（M68，12-02 抽检不过关后）────────────────────────────────────
from disambiguation import name_gate  # noqa: E402


def test_name_gate_stops_the_spot_check_garbage_and_lets_real_names_through():
    for bad in ("q21d", "0.02mg/kg", "0.5mL Intramuscular Injection", "group 1", "group ii", "solution for injection", "intravenous drip",
                "A hydrogel containing erythropoietin", "PASI 75 n(%) subcutaneously at Week 12", "NSAIDS", "VKA", "Opioid based protocol",
                "Cetuximab/Gemcitabine", "standard of care"):
        assert name_gate.garbage_reason(bad), bad
    for good in ("taxol", "Imatinib Mesylate", "Trastuzumab", "Mitoxantrone Liposome", "A-005", "PPI-1011", "ARM011", "Truvada (FTC & Tenofovir)", "Water for injection"):
        assert name_gate.garbage_reason(good) == "", good
    assert name_gate.garbage_reason("Truvada / Descovy", "library") == ""  # 字典那边复方药本来就有名字


def test_ncit_non_drug_concepts_are_never_a_link_target_and_garbage_own_names_never_auto_link():
    assert name_gate.ncit_ok(["Pharmacologic Substance"]) and not name_gate.ncit_ok(["Gene or Genome"]) and not name_gate.ncit_ok(["Classification"])
    idx = make_index()
    idx.ncit_names["solution for injection"] = {"C42945"}
    idx.ncit_info["C42945"] = {"name": "Injectable Solution Dosage Form", "definition": "", "parents": [], "semantic": ["Biomedical or Dental Material"]}
    r = run("solution for injection", idx=idx)["identity"]
    assert r["status"] == "human" and r["step"] == "gate" and r["gate"]["side"] == "library"  # 对面不是药
    idx.skel_names["taxol"] = {"CHEMBL428647"}
    assert run("q21d", {"aliases": ["Taxol"], "tumor": None, "text": ""}, idx=idx)["identity"]["step"] == "gate"  # 给药计划写法借了别名也不连
    assert run("NSAIDS", {"aliases": ["Taxol"], "tumor": None, "text": ""}, idx=idx)["identity"]["gate"]["side"] == "own"
    assert run("taxol", idx=idx)["identity"]["status"] == "matched"
    # 登记库别名栏里的垃圾叫法不拿来对
    assert run("RMC-035", {"aliases": ["solution for injection"], "tumor": None, "text": ""}, idx=idx)["identity"]["status"] == "new"


def hard_idx():
    idx = make_index()
    for code, node, name in (("A001", "CHEMBL901", "CEVARETIGENE"), ("NYM032", "CHEMBL902", "177Lu-NYM032"), ("Q12", "CHEMBL903", "DEL(4Q12)"),
                             ("AMG510", "CHEMBL904", "SOTORASIB"), ("PRO229", "CHEMBL905", "CD5L gene"), ("ZZB777", "CHEMBL906", "ZZB777")):
        idx.skel_compact[code] = {node}
        idx.skel_name[node] = name
    return idx


def frag(name, code, idx):
    """M10 从长名字里抽出代号建的对象：名字是原话，id_value 是代号。"""
    obj = {"object_id": "drug:dev_code:" + code, "name": name, "id_scheme": "dev_code", "id_value": code}
    return resolve_one(obj, {"aliases": [], "tumor": None, "text": name}, idx, CFG)["identity"]


def test_dev_code_is_a_rule_candidate_subclass_needing_whole_name_alias_evidence_same_isotope_and_not_a_combo():
    idx = hard_idx()
    idx.skel_names.update({"a 001": {"CHEMBL901"}, "zzb777": {"CHEMBL906"}, "nym032": {"CHEMBL902"}, "pro 229": {"CHEMBL905"}, "amg 510": {"CHEMBL904"}})
    short = run("A-001", idx=idx)["identity"]
    assert short["status"] == "matched" and short["via"] == "code" and short["subclass"] == "dev_code/short"  # 去掉连字符不足 5 个字符：单独一小类，永远只出候选
    assert run("ZZB777", idx=idx)["identity"]["subclass"] == "dev_code/corroborated"
    assert "同位素" in frag("68Ga-NYM032", "NYM032", idx)["gate"]["reason"]
    assert "夹着别的字" in frag("Furosemide-Q12", "Q12", idx)["gate"]["reason"]
    assert "基因" in run("PRO-229", idx=idx)["identity"]["gate"]["reason"]
    assert "不是一个具体的药" in frag("AMG 510/Pembrolizumab", "AMG510", idx)["gate"]["reason"]  # 复方不连单药
    no_evidence = hard_idx()  # 别名表里没有这种写法：不提候选
    assert run("AMG-510", idx=no_evidence)["identity"]["status"] == "new"


def test_public_ids_and_alias_tiers_carry_a_subclass_for_per_subclass_spot_checks():
    i = run("Trastuzumab")["identity"]
    assert i["subclass"] == "exact/own/drug_lib/plain"
    i2 = run("Trastuzumab", {"aliases": [], "tumor": None, "text": ""})["identity"]
    assert i2["subclass"].startswith("exact/")
    b = run("Nasal spray dexmedetomidine", {"aliases": ["Trastuzumab"], "tumor": None, "text": ""})["identity"]
    assert b["status"] == "matched" and b["subclass"] == "exact/borrowed/drug_lib/plain"  # 借了试验别名栏的叫法：单独一类


def test_dose_ratio_is_not_a_combo_and_dose_tails_are_stripped_for_the_review_list():
    from disambiguation import name_gate as g

    for ok in ("gabapentin 1200mg/day", "Lidocaine 2.5mg/kg", "Erenumab 140MG/ML [Aimovig]"):
        assert g.garbage_reason(ok) == "", ok
    assert g.garbage_reason("Cetuximab/Gemcitabine")
    assert g.dose_stripped("gabapentin 1200mg/day") == "gabapentin" and g.dose_stripped("Erenumab 140MG/ML [Aimovig]") == "Erenumab"
    assert g.dose_stripped("Docetaxel") == ""
    assert g.own_text_kind("Taclonex Ointment") == "plain" and g.own_text_kind("tramadol, acetaminophen") == "multi_text" and g.own_text_kind("Testosterone replacement") == "multi_text"


def test_ncit_targets_must_be_drugs_proteins_genes_receptors_antigens_elements_are_not():
    from disambiguation import name_gate as g

    assert g.ncit_ok(["Pharmacologic Substance", "Amino Acid, Peptide, or Protein"])  # 同时是药物物质的抗体、蛋白药照认
    for not_drug in (["Amino Acid, Peptide, or Protein"], ["Immunologic Factor"], ["Gene or Genome"], ["Receptor"], ["Element, Ion, or Isotope"], ["Enzyme"], []):
        assert not g.ncit_ok(not_drug), not_drug
