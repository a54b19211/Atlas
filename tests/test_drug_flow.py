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
    idx.ncit_info.update({"C152237": {"name": "Rivoceranib", "definition": "A VEGFR2 inhibitor", "parents": ["VEGFR2 Inhibitor"], "semantic": []},
                          "C777": {"name": "GC101", "definition": "Autologous tumor infiltrating lymphocytes for cancer", "parents": ["Cell Therapy"], "semantic": []}})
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


def test_alias_column_pairs_between_our_own_objects_pick_the_smallest_id():
    idx = DrugIndex()
    idx.own["xyz 1"] = [("drug:dev_code:XYZ1", "name"), ("drug:name:abc", "alias")]
    obj = {"object_id": "drug:name:zzz", "name": "xyz 1", "id_scheme": "name", "id_value": "xyz 1"}
    r = resolve_one(obj, {"aliases": [], "tumor": None, "text": ""}, idx, CFG)
    assert r["identity"]["anchor"]["object_id"] == "drug:dev_code:XYZ1" and r["identity"]["step"] == "alias_pair" and r["method"] == "registry"
    small = resolve_one({**obj, "object_id": "drug:dev_code:AAA"}, {"aliases": [], "tumor": None, "text": ""}, idx, CFG)
    assert small["identity"]["status"] == "new" and small["identity"]["paired_with"]  # 自己编号最小，自己当锚点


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


def test_a_drug_with_a_chembl_node_and_an_rxnorm_ingredient_node_is_one_drug_but_two_chembl_nodes_stay_ambiguous():
    idx = make_index()
    idx.skel_names["paclitaxel"] = {"CHEMBL428647", "RXNORM:56946"}  # 骨架里 Paclitaxel 有两个节点，M51 的同名对没有配 RxNorm
    r = run("Paclitaxel", idx=idx)
    assert r["identity"]["status"] == "matched" and r["identity"]["anchor"]["node_ids"] == ["CHEMBL428647", "RXNORM:56946"]
    idx.skel_names["twin2"] = {"CHEMBL1", "CHEMBL2", "RXNORM:9"}
    assert run("twin2", idx=idx)["identity"]["status"] == "human"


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


def test_two_chembl_nodes_that_differ_only_by_anhydrous_hydrate_or_salt_are_one_drug_and_targets_are_the_union_of_nodes():
    idx = make_index()
    idx.skel_names["docetaxel"] = {"CHEMBL3545252", "CHEMBL92"}
    idx.skel_name.update({"CHEMBL3545252": "DOCETAXEL", "CHEMBL92": "DOCETAXEL ANHYDROUS"})
    r = run("Docetaxel", idx=idx)
    a = r["identity"]["anchor"]
    assert r["identity"]["status"] == "matched" and a["node_ids"] == ["CHEMBL3545252", "CHEMBL92"] and a["id_value"] == "CHEMBL3545252"  # 挂到不带 anhydrous 的那个，两个节点都带着
    assert r["identity"]["merged"]["rule"] == "hydrate_or_salt" and r["identity"]["merged"]["names"] == ["DOCETAXEL", "DOCETAXEL ANHYDROUS"]
    idx.skel_names["cabo"] = {"CHEMBL10", "CHEMBL11"}  # 两个名字不是只差这类词：仍转人工
    idx.skel_name.update({"CHEMBL10": "CABOZANTINIB", "CHEMBL11": "CABOZANTINIB MALATE X"})
    assert run("cabo", idx=idx)["identity"]["status"] == "human"
    idx.skel_names["salty"] = {"CHEMBL20", "CHEMBL21", "CHEMBL22"}  # 三个节点：两个带盐、一个不带 → 并到不带的那个
    idx.skel_name.update({"CHEMBL20": "IMATINIB", "CHEMBL21": "IMATINIB MESYLATE", "CHEMBL22": "IMATINIB HYDROCHLORIDE"})
    assert run("salty", idx=idx)["identity"]["anchor"]["node_ids"][0] == "CHEMBL20"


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
