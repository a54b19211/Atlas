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


def test_same_claim_ignores_version():
    old = {"value": ["PHASE2"], "method": "registry", "version_id": "x"}
    assert objects.same_claim(old, {"value": ["PHASE2"], "method": "registry", "version_id": "y"})
    assert not objects.same_claim(old, {"value": ["PHASE3"], "method": "registry"})
    assert not objects.same_claim(None, old)


def test_trial_plan():
    plan = objects.trial_plan(ITEM)
    assert plan["trial"]["object_id"] == "trial:nct:NCT01234567"
    assert plan["org"]["object_id"] == "org:registry_name:jiangsu hengrui medicine"
    assert sorted(d["object_id"] for d in plan["drugs"]) == ["drug:dev_code:SHR1316", "drug:name:carboplatin"]
    by = {c["predicate"]: c for c in plan["claims"]}
    assert set(by) == {"trial.phase", "trial.status", "trial.sponsor", "trial.studies", "trial.site_countries"}
    assert by["trial.site_countries"]["value"] == ["China", "Japan"] and by["trial.site_countries"]["quote"] == "China, Japan"
    assert by["trial.sponsor"]["quote"] == "Jiangsu HengRui Medicine Co., Ltd."
    assert all(c["method"] == "registry" and c["version_id"] == "a" * 64 for c in plan["claims"])
    assert plan["countries"] == ["China", "Japan"]
    assert objects.trial_plan({**ITEM, "source_id": "nmpa"}) is None
