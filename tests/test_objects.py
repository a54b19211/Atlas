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
    assert sorted(d["object_id"] for d in plan["drugs"]) == ["drug:dev_code:SHR1316", "drug:name:carboplatin"]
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
    assert codes("ADI-PEG20") == []  # PEG20 前面紧挨连字符，不单独算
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
