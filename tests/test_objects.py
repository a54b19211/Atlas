"""core_engine/objects.py：名字规范化、研发代号、说法去重、一个 CT 版本 → 对象和说法（不连库不联网）。"""
from core_engine import objects

ITEM = {"source_id": "clinicaltrials", "source_record_id": "NCT01234567", "version_id": "a" * 64,
        "facts": {"trial_id": "NCT01234567", "status": "RECRUITING", "phase": ["PHASE2", "PHASE3"],
                  "lead_sponsor": {"name": "Jiangsu HengRui Medicine Co., Ltd.", "class": "INDUSTRY"},
                  "interventions": [{"type": "DRUG", "name": "SHR-1316"}, {"type": "DRUG", "name": "Placebo"},
                                    {"type": "DRUG", "name": "Carboplatin"}, {"type": "PROCEDURE", "name": "Surgery"}],
                  "locations": [{"country": "China"}, {"country": "China"}, {"country": "Japan"}]}}


def test_normalize_and_dev_code():
    assert objects.normalize_name("Jiangsu HengRui Medicine Co., Ltd.", org=True) == "jiangsu hengrui medicine"
    assert objects.normalize_name("ＡＢＣ  Pharma, Inc", org=True) == "abc pharma"
    assert objects.dev_code("ISM001-055") == "ISM001055"
    assert objects.dev_code("ABC-123") == objects.dev_code("abc123") == "ABC123"
    assert objects.dev_code("Carboplatin") == "" and objects.dev_code("Placebo") == ""
    assert objects.drug_key("Carboplatin ") == ("name", "carboplatin")


def test_same_claim_ignores_version_and_asks_for_a_source_date_when_the_new_claim_has_one():
    old = {"value": ["PHASE2"], "method": "registry", "version_id": "x"}
    assert objects.same_claim(old, {"value": ["PHASE2"], "method": "registry", "version_id": "y"})  # 没有日期的说法：原规则
    assert not objects.same_claim(old, {"value": ["PHASE3"], "method": "registry"})
    assert not objects.same_claim(None, old)
    dated = {"value": ["PHASE2"], "method": "registry", "source_date": "2026-11-24"}
    assert not objects.same_claim(old, dated)                                    # M10-R2：最新一条没有 source_date，补一条带日期的
    assert objects.same_claim({**old, "source_date": "2026-01-01"}, dated)       # 最新一条已有 source_date：不追加


def test_trial_plan():
    plan = objects.trial_plan(ITEM)
    assert plan["trial"]["object_id"] == "trial:nct:NCT01234567"
    assert plan["org"]["object_id"] == "org:registry_name:jiangsu hengrui medicine"
    assert sorted(d["object_id"] for d in plan["studies_drugs"]) == ["drug:dev_code:SHR1316", "drug:name:carboplatin"]
    assert "drugs" not in plan  # 12-01：trial.studies 老路子只写说法，不再有药对象要建
    by = {c["predicate"]: c for c in plan["claims"]}
    assert set(by) == {"trial.phase", "trial.status", "trial.sponsor", "trial.studies", "trial.site_countries",
                       "trial.test_drugs", "trial.conditions"}
    assert by["trial.site_countries"]["value"] == ["China", "Japan"] and by["trial.site_countries"]["quote"] == "China, Japan"
    assert by["trial.sponsor"]["quote"] == "Jiangsu HengRui Medicine Co., Ltd."
    assert all(c["method"] == "registry" and c["version_id"] == "a" * 64 and c["source_date"] is None for c in plan["claims"])
    assert plan["countries"] == ["China", "Japan"]
    assert objects.trial_plan({**ITEM, "source_id": "nmpa"}) is None


def test_dev_codes_are_found_inside_names_and_generic_names_lose_their_tail_words():
    codes = lambda n: [c for c, _ in objects.find_dev_codes(n)]  # noqa: E731
    assert codes("HMPL-306 Regimen") == ["HMPL306"] and codes("YL201 for Injection") == ["YL201"]
    assert codes("HSK47388 tablets (I)") == ["HSK47388"] and codes("SHR-A1811") == ["SHRA1811"]
    assert codes("ISM001-055") == ["ISM001055"] and codes("FG-3246") == ["FG3246"]
    assert codes("ABC-123 plus XYZ 4567") == ["ABC123", "XYZ4567"]  # 一个名称几个代号就几个药
    assert codes("Ivonescimab Dose 10") == [] and codes("Onradivir tablet") == []  # Dose 10 不是代号
    assert codes("ADI-PEG20") == ["ADIPEG20"]  # 前面紧挨着"大写字母加连字符"的一段算进代号（11-30）
    clean = objects.clean_generic_name
    assert clean("Ivonescimab Dose 1") == "ivonescimab" and clean("Ivonescimab RP3D") == "ivonescimab"
    assert clean("Onradivir tablet") == "onradivir" and clean("Foo Bar for Injection") == "foo bar"
    assert clean("Ivonescimab Injection Dose 2") == "ivonescimab" and clean("Tablets") == ""


FACTS = {"trial_id": "NCT06387069", "conditions": ["Acute Myeloid Leukemia"],
         "interventions": [{"type": "DRUG", "name": "HMPL-306 Regimen"}, {"type": "DRUG", "name": "Salvage Chemotherapy Regimen"}],
         "arm_groups": [{"type": "EXPERIMENTAL", "interventionNames": ["Drug: HMPL-306 Regimen"]},
                        {"type": "ACTIVE_COMPARATOR", "interventionNames": ["Drug: Salvage Chemotherapy Regimen"]}],
         "condition_mesh": [{"id": "D015470", "term": "Leukemia, Myeloid, Acute"}]}


def test_test_drugs_come_from_experimental_arms_only_drug_types_no_placebo_and_fallback_marks_arm_unknown():
    ids = lambda f: ([d["object_id"] for d in objects.test_drugs_of(f)[0]], objects.test_drugs_of(f)[1])  # noqa: E731
    assert ids(FACTS) == (["drug:dev_code:HMPL306"], False)  # 没有 Salvage chemotherapy
    mixed = {"interventions": [{"type": "DRUG", "name": "Spot-ink"}, {"type": "DEVICE", "name": "PA/US device"},
                               {"type": "OTHER", "name": "Placebo"}, {"type": "BIOLOGICAL", "name": "SHR-1209"}],
             "arm_groups": [{"type": "EXPERIMENTAL", "interventionNames": ["Procedure: TAD", "Device: PA/US device", "Drug: Spot-ink",
                                                                           "Biological: SHR-1209", "Drug: placebo"]},
                            {"type": "EXPERIMENTAL", "interventionNames": ["Drug: Spot-ink"]}]}
    assert ids(mixed) == (["drug:dev_code:SHR1209", "drug:name:spot ink"], False)
    no_arms = {"interventions": mixed["interventions"], "arm_groups": []}
    assert ids(no_arms) == (["drug:dev_code:SHR1209", "drug:name:spot ink"], True)  # 退回全部药物类干预
    drugs, _ = objects.test_drugs_of({"interventions": [{"type": "DRUG", "name": "Onradivir tablet"}],
                                      "arm_groups": [{"type": "EXPERIMENTAL", "interventionNames": ["Drug: Onradivir tablet"]}]})
    assert drugs == [{"object_id": "drug:name:onradivir", "kind": "drug", "id_scheme": "name", "id_value": "onradivir",
                      "name": "Onradivir tablet"}]


def test_trial_plan_builds_conditions_first_posted_and_dates_from_the_version():
    item = {"source_id": "clinicaltrials", "source_record_id": "NCT06387069", "version_id": "b" * 64, "facts": FACTS,
            "source_published_at": {"value": "2024-04-26", "meaning": "registry_first_posted"},
            "source_updated_at": {"value": "2026-11-24", "meaning": "registry_update_posted"}}
    plan = objects.trial_plan(item)
    by = {c["predicate"]: c for c in plan["claims"]}
    assert by["trial.test_drugs"]["value"] == {"drugs": [{"object_id": "drug:dev_code:HMPL306", "name": "HMPL-306 Regimen"}],
                                               "arm_unknown": False}
    assert by["trial.conditions"]["value"] == [{"object_id": "condition:mesh:D015470", "term": "Leukemia, Myeloid, Acute"}]
    assert by["trial.first_posted"]["value"] == "2024-04-26" and by["trial.first_posted"]["event_date"] == "2024-04-26"
    assert all(c["source_date"] == "2026-11-24" for c in plan["claims"]) and by["trial.studies"].get("event_date") is None
    assert {o["object_id"] for o in plan["extra"]} == {"drug:dev_code:HMPL306", "condition:mesh:D015470"}
    # 没有 MeSH：值是空列表，原来的适应症文字记在 quote 里；没有首次公布日就不写这条
    bare = objects.trial_plan({**item, "facts": {**FACTS, "condition_mesh": []}, "source_published_at": None})
    by = {c["predicate"]: c for c in bare["claims"]}
    assert by["trial.conditions"]["value"] == [] and by["trial.conditions"]["quote"] == "Acute Myeloid Leukemia"
    assert "trial.first_posted" not in by


def test_dev_code_rules_tightened_on_11_30():
    codes = lambda n: [c for c, _ in objects.find_dev_codes(n)]  # noqa: E731
    # (c) 前面紧挨着"2–6 个大写字母加连字符"的一段算进代号；小写或大小写混着的不算
    assert codes("SHR-A1811 for Injection") == ["SHRA1811"] and codes("TQ-B3525") == ["TQB3525"]
    assert codes("BGB-R046") == ["BGBR046"] and codes("HMPL-306 Regimen") == ["HMPL306"]
    assert codes("anti-CD19 CAR-T cells") == [] and codes("Vac-T01") == []
    # (a) 字母和数字隔着空格：字母部分要全大写且不少于 2 个字母
    assert codes("QL 1101") == ["QL1101"] and codes("BAY 86-5321") == ["BAY865321"]
    assert codes("Aspirin 100mg for 12-month") == [] and codes("Vitamin D 3000 IU") == []
    assert codes("and 800mg") == [] and codes("for 48 weeks") == [] and codes("A 10-mL") == []
    # (b) not_codes：字母部分是 CD、IL、COVID、PCV、PPSV、HPV 的，整个片段是 F18、B12、Q10、U100 的，不按代号认
    assert codes("COVID-19 Vaccine (Vero Cell), Inactivated") == [] and codes("CD19 CAR-T") == []
    assert codes("PCV13") == [] and codes("IL-2") == [] and codes("FDG F18") == [] and codes("Coenzyme Q10") == []
    assert codes("Vitamin B12") == [] and codes("Insulin U100") == [] and codes("CD19 plus SHR-1316") == ["SHR1316"]


def test_names_with_a_not_code_fall_back_to_the_name_rule_in_test_drugs():
    def drugs(name):
        f = {"interventions": [{"type": "BIOLOGICAL", "name": name}],
             "arm_groups": [{"type": "EXPERIMENTAL", "interventionNames": [f"Biological: {name}"]}]}
        return [d["object_id"] for d in objects.test_drugs_of(f)[0]]
    assert drugs("COVID-19 Vaccine (Vero Cell), Inactivated") == ["drug:name:covid 19 vaccine vero cell inactivated"]
    assert drugs("Vitamin D 3000 IU") == ["drug:name:vitamin d 3000 iu"]
    assert drugs("SHR-A1811 for Injection") == ["drug:dev_code:SHRA1811"]


def test_dev_code_suffix_and_digit_count_rules_of_11_30_evening():
    codes = lambda n: [c for c, _ in objects.find_dev_codes(n)]  # noqa: E731
    # (d) 后缀只认紧贴着的 1–2 个字母，或连字符加 1–4 位数字；空格后面的数字一律不算（剂量）
    assert codes("HMPL-306 100 mg") == ["HMPL306"] and codes("YL201 2 mg") == ["YL201"] and codes("SHR1316 20 mg") == ["SHR1316"]
    assert codes("BAY 86-5321") == ["BAY865321"] and codes("NNC0487-0111") == ["NNC04870111"]
    assert codes("TPN171H") == ["TPN171H"] and codes("SCTV01E") == ["SCTV01E"] and codes("ISM001-055") == ["ISM001055"]
    # (e) 数字一般 2–7 位；字母部分不少于 2 个字母时放宽到 9 位；单个字母加 8 位数字不认（批准文号）
    assert codes("PF-07220060") == ["PF07220060"] and codes("JNJ-77242113") == ["JNJ77242113"]
    assert codes("H31022111") == [] and codes("H3102211") == ["H3102211"]


def test_dev_code_with_a_space_or_hyphen_and_space_before_the_letter_is_the_same_code_and_routes_are_not_merged():
    codes = lambda n: [c for c, _ in objects.find_dev_codes(n)]  # noqa: E731
    for written in ("SHR-A1811", "SHRA1811", "SHR A1811", "SHR- A1811"):  # 四种写法同一个代号
        assert codes(written) == ["SHRA1811"], written
        assert codes(f"{written} for Injection") == ["SHRA1811"]
    assert codes("TQ B3525") == ["TQB3525"]
    # 给药方式这类前缀不并进去：IV A123 → A123（和以前一样）
    assert codes("IV A123") == ["A123"] and codes("SC B456 injection") == ["B456"] and codes("BID A123") == ["A123"]
    # 原有的例子照样
    assert codes("Aspirin 100mg for 12-month") == [] and codes("Vitamin D 3000 IU") == [] and codes("and 800mg") == []
    assert codes("BAY 86-5321") == ["BAY865321"] and codes("QL 1101") == ["QL1101"] and codes("HMPL-306 100 mg") == ["HMPL306"]
    assert codes("anti-CD19 CAR-T cells") == [] and codes("COVID-19 Vaccine (Vero Cell), Inactivated") == []


def test_gene_plus_mutation_is_not_a_dev_code_on_either_side_but_a_real_prefix_still_merges():
    codes = lambda n: [c for c, _ in objects.find_dev_codes(n)]  # noqa: E731
    for name in ("BRAF V600E mutation inhibitor", "KRAS G12D-EIEs", "KRAS G12V mRNA Vaccine", "EGFR L858R TKI", "EGFR T790M inhibitor",
                 "IDH1 R132H vaccine", "BRAF-V600E inhibitor", "NRAS Q61K peptide"):
        assert codes(name) == [], name  # 不并成 BRAFV600E，也不单取 V600E
    assert codes("LCAR- F33S cells intravenous infusion") == ["LCARF33S"]  # LCAR 不是基因：照样并
    assert codes("SHR- A1811+ Pyrotinib") == ["SHRA1811"] and codes("SHR-1316 plus KRAS G12C inhibitor") == ["SHR1316"]
    drugs = lambda name: [d["object_id"] for d in objects.test_drugs_of({  # 退回按通用名处理
        "interventions": [{"type": "DRUG", "name": name}],
        "arm_groups": [{"type": "EXPERIMENTAL", "interventionNames": [f"Drug: {name}"]}]})[0]]
    assert drugs("KRAS G12D-EIEs") == ["drug:name:kras g12d eies"]


def _drug_ids(name: str) -> list[str]:
    facts = {"interventions": [{"type": "DRUG", "name": name}],
             "arm_groups": [{"type": "EXPERIMENTAL", "interventionNames": [f"Drug: {name}"]}]}
    return [d["object_id"] for d in objects.test_drugs_of(facts)[0]]


def test_several_drugs_in_one_cell_are_split_and_regimens_and_non_drugs_get_no_drug_object():
    assert objects.split_drug_names("camrelizumab + famitinib") == ["camrelizumab", "famitinib"]
    assert objects.split_drug_names("A; B and C plus D combined with E") == ["A", "B", "C", "D", "E"]
    assert objects.split_with_aliases("Rivoceranib (Apatinib)") == [("Rivoceranib", ["Apatinib"])]  # 括号里是另一个叫法，不是第二个药
    assert objects.split_drug_names("PD-1/CTLA-4 bispecific") == ["PD-1/CTLA-4 bispecific"]  # 斜杠不拆
    assert objects.split_drug_names("7+3 regimen") == ["3 regimen"] and _drug_ids("7+3 regimen") == []  # 没有字母的段丢掉，剩下去掉尾词后没有字母的也不建
    assert _drug_ids("camrelizumab + famitinib") == ["drug:name:camrelizumab", "drug:name:famitinib"]
    assert _drug_ids("Rivoceranib (Apatinib)") == ["drug:name:rivoceranib"]
    assert _drug_ids("SHR-A1811+ Pyrotinib") == ["drug:dev_code:SHRA1811", "drug:name:pyrotinib"]
    assert _drug_ids("PD-1/CTLA-4 bispecific antibody") == ["drug:name:pd 1 ctla 4 bispecific antibody"]
    # 括号里不是单独药名的（I、剂量、多个词）不拆，原来的写法照旧
    assert _drug_ids("HSK47388 tablets (I)") == ["drug:dev_code:HSK47388"] and _drug_ids("Foo (100mg)") == ["drug:name:foo"]
    # 化疗方案缩写不是一个药
    assert _drug_ids("Orelabrutinib + R-CHOP") == ["drug:name:orelabrutinib"]
    assert _drug_ids("FOLFOX regimen") == [] and _drug_ids("mFOLFOX6") == [] and _drug_ids("XELOX") == [] and _drug_ids("R-CHOP") == []
    # 放疗、手术、安慰剂、支持治疗、标准治疗这类不是药
    for name in ("Radiotherapy", "Surgery", "Placebo", "Best supportive care", "Standard of care", "Concurrent chemoradiotherapy",
                 "GP induction chemotherapy", "Stereotactic body radiotherapy"):
        assert _drug_ids(name) == [], name
    assert _drug_ids("Toripalimab plus concurrent chemoradiotherapy") == ["drug:name:toripalimab"]
    assert _drug_ids("Camrelizumab + placebo") == ["drug:name:camrelizumab"]  # 原来整个名字因含 placebo 被丢掉


def test_an_abbreviation_in_brackets_is_not_another_drug():
    assert objects.split_drug_names("Azacitidine (AZA)") == ["Azacitidine"]
    assert objects.split_drug_names("Iparomlimab and Tuvonralimab (QL1706)") == ["Iparomlimab and Tuvonralimab (QL1706)"]  # 不拆名单上的名字整段不拆
    assert _drug_ids("Temozolomide (TMZ)") == ["drug:name:temozolomide"]
    assert _drug_ids("hepatic arterial infusion chemotherapy (HAIC)") == []  # 前面是不是药的写法，简称也不建


def test_aliases_in_brackets_no_split_list_and_chemotherapy_with_a_real_drug_name():
    facts = {"interventions": [{"type": "DRUG", "name": "Rivoceranib (Apatinib)"}],
             "arm_groups": [{"type": "EXPERIMENTAL", "interventionNames": ["Drug: Rivoceranib (Apatinib)"]}]}
    drugs, _ = objects.test_drugs_of(facts)
    assert [(d["object_id"], d.get("aliases")) for d in drugs] == [("drug:name:rivoceranib", ["Apatinib"])]  # 一个药、一个可能的另一个叫法
    plan = objects.trial_plan({"source_id": "clinicaltrials", "version_id": "v", "facts": {**facts, "trial_id": "NCT00000001"}})
    value = {c["predicate"]: c["value"] for c in plan["claims"]}["trial.test_drugs"]
    assert value["drugs"] == [{"object_id": "drug:name:rivoceranib", "name": "Rivoceranib", "possible_aliases": ["Apatinib"]}]
    assert [o["object_id"] for o in plan["extra"] if o["kind"] == "drug"] == ["drug:name:rivoceranib"]  # 不为括号里的名字另建药对象
    # 代号仍然只跟紧挨着它的那个名字
    assert _drug_ids("Pembrolizumab and Lenvatinib (E7080)") == ["drug:dev_code:E7080", "drug:name:pembrolizumab"]
    # 不拆名单：整段一个药，按代号认；括号里写代号也一样；名单外的 and 照拆
    assert _drug_ids("Iparomlimab and Tuvonralimab") == ["drug:dev_code:QL1706"]
    assert _drug_ids("Iparomlimab and Tuvonralimab (QL1706)") == ["drug:dev_code:QL1706"]
    assert _drug_ids("Foo and Bar") == ["drug:name:bar", "drug:name:foo"]
    assert all(e.get("source") for e in objects.load_drug_words()["no_split"])  # 没有出处的不许加
    # 含 chemotherapy 的一段：有具体药名只丢泛称
    assert _drug_ids("Paclitaxel chemotherapy") == ["drug:name:paclitaxel"]
    assert _drug_ids("Ivonescimab Combined With Chemotherapy") == ["drug:name:ivonescimab"]
    assert _drug_ids("Neoadjuvant Chemotherapy (NACT)") == [] and _drug_ids("Platinum-based chemotherapy") == [] and _drug_ids("Chemotherapy drug") == []
    only_known = {"docetaxel"}
    docetaxel = {"interventions": [{"type": "DRUG", "name": "Docetaxel chemotherapy"}, {"type": "DRUG", "name": "Zzzzzz chemotherapy"}],
                 "arm_groups": [{"type": "EXPERIMENTAL", "interventionNames": ["Drug: Docetaxel chemotherapy", "Drug: Zzzzzz chemotherapy"]}]}
    assert [d["object_id"] for d in objects.test_drugs_of(docetaxel, known=lambda n: n in only_known)[0]] == ["drug:name:docetaxel"]  # 有别名索引就问它


def test_brackets_that_stay_are_not_split_inside_and_a_placebo_dosage_form_is_not_a_drug():
    assert _drug_ids("QL1706 (bispecific antibody targeting PD-1 and CLTA-4)") == ["drug:dev_code:QL1706"]  # 括号里的 and 不拆
    assert objects.split_drug_names("Foo (high dose and low dose) + Bar") == ["Foo (high dose and low dose)", "Bar"]
    for name in ("Placebo capsule", "Placebo tablet", "matching placebo injection"):
        assert _drug_ids(name) == [], name  # 安慰剂加剂型，不是药
    for name in ("Placebo for Upadacitinib", "HL-1186 placebo", "HDM1005 injection or placebo"):
        assert _drug_ids(name) == [], name  # 含 placebo 的一段整段不建（和以前一样）；用加号拆开的才只丢 placebo 那一段
    assert _drug_ids("HR091506 tablets + placebo of febuxostat tablets") == ["drug:dev_code:HR091506"]


def test_cell_therapy_and_bispecific_are_not_split_on_and_and_descriptions_in_brackets_are_dropped():
    assert _drug_ids("CD19 and CD22 targeted CAR-T cells") == ["drug:name:cd19 and cd22 targeted car t cells"]  # 整段一个药
    assert _drug_ids("Autologous humanized anti-CD19 and anti-CD20 dual specific CAR-T Cells") == [
        "drug:name:autologous humanized anti cd19 and anti cd20 dual specific car t cells"]
    for name in ("anti-BCMA and CD19 CART cells", "CD19 and CD20 CAR T cells", "BCMA and GPRC5D TCR-T", "EGFR and cMET bispecific antibody",
                 "PD-1 and CTLA-4 dual targeting antibody", "CD19 and CD22 NK cells", "T cells and something"):
        assert len(_drug_ids(name)) == 1, name
    assert _drug_ids("Foo + CD19 and CD22 CAR-T cells") == ["drug:name:cd19 and cd22 car t cells", "drug:name:foo"]  # 加号照拆
    assert _drug_ids("Anlotinib and Benmelstobart") == ["drug:name:anlotinib", "drug:name:benmelstobart"]  # 普通的 and 照拆
    assert _drug_ids("Beclometasone Dipropionate and Formoterol Inhalation Aerosol") == [
        "drug:name:beclometasone dipropionate", "drug:name:formoterol inhalation aerosol"]  # 复方制剂拆成成分
    assert _drug_ids("5-Fluorouracil/Leucovorin") == ["drug:name:5 fluorouracil leucovorin"]  # 斜杠不拆
    # 括号里是说明（剂型、给药途径、剂量和单位）：丢掉，不记别名；是另一个叫法的照记
    def aliases(name):
        return [d.get("aliases") for d in objects.test_drugs_of({
            "interventions": [{"type": "DRUG", "name": name}],
            "arm_groups": [{"type": "EXPERIMENTAL", "interventionNames": [f"Drug: {name}"]}]})[0]]
    assert aliases("Docetaxel for injection (Albumin-bound)") == [None]
    assert aliases("Foo (oral)") == [None] and aliases("Foo (intravenous infusion)") == [None] and aliases("Foo (10 mg/kg)") == [None]
    assert aliases("Foo (5%)") == [None] and aliases("Foo (tablets)") == [None]
    assert aliases("Trastuzumab (Herceptin)") == [["Herceptin"]] and aliases("Foo (AK104 injection)") == [None]  # 带代号的括号不当说明丢


def test_the_ticked_non_drug_words_regimens_and_modifiers_make_no_drug_object():
    for name in ("Immunotherapy combined with chemotherapy", "SOX plus PD-1 inhibitor", "PD-1 antibody", "PD-1", "GP+PD-1", "HAIC", "Targeted Therapy (anti-VEGF)",
                 "Androgen Deprivation Therapy (ADT)", "Aromatase Inhibitor (AI)", "Corticosteroids", "Probiotics", "Fecal microbiota transplantation (FMT)",
                 "Lymphodepleting chemotherapy", "Hypofractionated radiotherapy", "Thoracic radiotherapy", "Postoperative Radiotherapy",
                 "Definitive intensity-modulated radiotherapy (IMRT)", "salvage surgery", "Stereotactic radiotherapy", "VEN", "Vin"):
        assert _drug_ids(name) == [], name
    assert _drug_ids("HRS-4642 + AG") == ["drug:dev_code:HRS4642"] and _drug_ids("Ivonescimab +mFOLFOXIRI +celecoxib") == [
        "drug:name:celecoxib", "drug:name:ivonescimab"]
    assert _drug_ids("Darolutamide combined with ADT") == ["drug:name:darolutamide"] and _drug_ids("HRS-4642+NALIRIFOX") == ["drug:dev_code:HRS4642"]
    assert _drug_ids("Irinotecan Liposome Injection combined with 5-FU/LV") == ["drug:name:irinotecan liposome"]  # 真药留下
    assert _drug_ids("Utidelone Capsule Plus Capecitabine") == ["drug:name:capecitabine", "drug:name:utidelone"]
    assert _drug_ids("Mesenchymal Stem Cells (MSCs)") == ["drug:name:mesenchymal stem cells"]


def test_short_words_only_count_when_they_are_the_whole_segment_and_a_specific_drug_survives_a_generic_term():
    for name in ("TKI", "tki", "ADT", "chemo", "VEN", "Vin", "AG"):  # 整段正好是它：不建
        assert _drug_ids(name) == [], name
    assert _drug_ids("EGFR-TKI Osimertinib") == ["drug:name:egfr tki osimertinib"]  # 名字里带着短词：不动
    assert _drug_ids("AG-221 tablets") == ["drug:dev_code:AG221"] and _drug_ids("ADT-001 injection") == ["drug:dev_code:ADT001"]
    assert _drug_ids("Venetoclax") == ["drug:name:venetoclax"] and _drug_ids("Vinorelbine") == ["drug:name:vinorelbine"]
    assert _drug_ids("Enzalutamide + ADT") == ["drug:name:enzalutamide"] and _drug_ids("Carboplatin + chemo") == ["drug:name:carboplatin"]
    # 整张"不是药"表的泛称都一样：含泛称的一段，留下具体药名，只丢泛称
    assert _drug_ids("PD-1 inhibitor sintilimab") == ["drug:name:sintilimab"] and _drug_ids("Sintilimab PD-1 inhibitor") == ["drug:name:sintilimab"]
    assert _drug_ids("anti-PD-1 antibody Toripalimab") == ["drug:name:toripalimab"] and _drug_ids("HAIC Tislelizumab") == ["drug:name:tislelizumab"]
    assert _drug_ids("Immunotherapy sintilimab") == ["drug:name:sintilimab"] and _drug_ids("Probiotics Lactobacillus") == ["drug:name:lactobacillus"]
    assert _drug_ids("PD-1 inhibitor") == []  # 没有具体药名：整段不建


def test_a_non_drug_segment_with_a_specific_drug_in_brackets_keeps_the_bracket_drug_but_not_an_abbreviation():
    assert _drug_ids("PD-1 antibody (Toripalimab)") == ["drug:name:toripalimab"]
    assert _drug_ids("Immunotherapy (Sintilimab)") == ["drug:name:sintilimab"]
    assert _drug_ids("VEN (Venetoclax)") == ["drug:name:venetoclax"]
    assert _drug_ids("CapOx(Capecitabine+ Oxaliplatin)") == ["drug:name:capecitabine", "drug:name:oxaliplatin"]
    assert _drug_ids("Concurrent chemoradiotherapy (cCRT)") == [] and _drug_ids("Standard of care (SoC)") == []  # 括号里只是简称：不留
    assert _drug_ids("Neoadjuvant Chemotherapy (NACT)") == [] and _drug_ids("PD-1 inhibitor") == []
    assert _drug_ids("Targeted Therapy (anti-VEGF)") == [] and _drug_ids("Endocrine Therapy (Optional)") == []  # 靶点类别、说明不是具体药名
    assert _drug_ids("Placebo (Sintilimab placebo)") == []  # 安慰剂括号里的不要
    assert _drug_ids("Rivoceranib (Apatinib)") == ["drug:name:rivoceranib"]  # 整段是药：括号里的仍是别名，不另建


def test_cn_codes_only_apply_to_chinese_drug_names():
    codes = lambda n: [c for c, _ in objects.find_dev_codes(n)]  # noqa: E731
    assert codes("聚维酮K30溶液") == [] and codes("XY-123杂质对照品") == []        # 整条不抽
    assert codes("抗OX40单抗注射液") == [] and codes("靶向KRAS-123注射液") == [] and codes("重组人P53腺病毒注射液") == []  # 前面紧挨着
    assert codes("EV71型疫苗") == [] and codes("ACYW135群脑膜炎疫苗") == [] and codes("BC01佐剂注射液") == []      # 后面紧挨着
    assert codes("抗菌肽PL-18栓") == ["PL18"]                                    # 隔着别的字：照认
    assert codes("伊匹木单抗N01注射液") == [] and codes("脂肪乳C14-24注射液") == []   # 整个代号在不是代号的名单里
    assert codes("A82注射液") == ["A82"] and codes("KD01片") == ["KD01"] and codes("NM57S注射液") == ["NM57S"]
    assert objects.find_dev_codes("RY_SW01细胞注射液") == [("RYSW01", "RY_SW01")]   # 下划线当连字符，名字记 RY_SW01
    # 没有汉字的药名：三张表和下划线规则都不起作用，结果和以前一样
    assert codes("anti OX40 K30 EV71") == ["OX40", "K30", "EV71"] and codes("RY_SW01") == ["SW01"]
    assert codes("N01 type") == ["N01"] and codes("Povidone K30 impurity") == ["K30"]


def test_cn_codes_second_round_12_01():
    codes = lambda n: [c for c, _ in objects.find_dev_codes(n)]  # noqa: E731
    assert codes("重组人源抗狂犬病毒单抗NM57S/NC08注射液组合制剂") == ["NM57S", "NC08"]  # 单抗的"抗"不挡
    assert codes("抗OX40单抗注射液") == [] and codes("重组人nsIL12溶瘤腺病毒注射液") == []  # 抗 OX40 和 重组人 照旧挡
    assert objects.find_dev_codes("Senl_B19自体T细胞注射液") == [("SENLB19", "Senl_B19")]  # 下划线前半截不论大小写都接上
    assert codes("人细小病毒B19核酸检测") == [] and codes("人细小病毒（B19）注射液") == []   # 单独的 B19 照旧挡
    assert codes("肉毒毒素参比品NT101") == [] and codes("重组人FGF21-Fc融合蛋白") == [] and codes("基因修饰BCL11A增强子") == []
    assert codes("Senl_B19") == ["B19"]                                           # 没有汉字：照旧


def test_dev_codes_d3s_001_and_hrs_4642_become_dev_code_objects():
    """M10 补（12-01，M22 查出）：D3S-001（字母数字字母再连字符）、HRS -4642（连字符前多一个空格）以前抽不出，
    试验药成了名称对象，对不上药审中心的突破性治疗名单。"""
    codes = lambda n: [c for c, _ in objects.find_dev_codes(n)]  # noqa: E731
    assert codes("D3S-001") == ["D3S001"] and codes("D3S-001胶囊") == ["D3S001"]
    assert codes("HRS -4642") == ["HRS4642"] and codes("HRS-4642注射液") == ["HRS4642"]
    assert _drug_ids("D3S-001") == ["drug:dev_code:D3S001"] and _drug_ids("HRS -4642") == ["drug:dev_code:HRS4642"]
    assert codes("COVID -19") == [] and codes("mg -100") == [] and codes("IL -12") == []  # 常见的"词 -数字"不当代号
