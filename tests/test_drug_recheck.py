"""core_engine/drug_recheck.py、drug_approval.py 和 objects 里两处补丁（M52 返工，产品 12-01 夜）：全是不连库的部分。"""
import json

import pytest

from core_engine import drug_approval as ap
from core_engine import drug_recheck as rc
from core_engine import global_trials as gt
from core_engine import objects
from core_engine.drug_identity import load_config

WORDS = objects.load_drug_words()


def test_code_with_thousands_comma_is_not_truncated_and_names_are_tidied():
    assert [c for c, _ in objects.find_dev_codes("CP-945,598", WORDS)] == ["CP945598"]
    assert [c for c, _ in objects.find_dev_codes("SHR-1210,200mg", WORDS)][:1] != ["SHR1210200"]  # 逗号后面不是正好 3 位数字的不并
    assert objects.tidy_name("HMPL-306 Regimen", WORDS) == "HMPL-306"
    assert objects.tidy_name("HSK47388 tablets (I)", WORDS) == "HSK47388"
    assert objects.tidy_name("Tucatinib (ONT-380)", WORDS) == "Tucatinib (ONT-380)"  # 括号里是另一个叫法：不动
    assert objects.tidy_name("SHR-A1811", WORDS) == "SHR-A1811"
    assert objects.tidy_name("PIPE-791 Dose A", WORDS) == "PIPE-791"


def test_spelling_key_equal_only_when_form_and_dose_are_the_only_difference():
    cfg = load_config()
    key = lambda n: rc.spelling_key(n, WORDS, cfg)  # noqa: E731
    assert key("Acetaminophen tablets") == key("acetaminophen")
    assert key("Crisaborole 2%") == key("crisaborole")
    assert key("Mitoxantrone Liposome") == key("mitoxantrone")
    assert key("Anti thymocyte globulin (ATG)") != key("Thymoglobulin")  # 名字不同的不并


def test_short_list_hits_only_whole_name_and_stays_short():
    assert rc.short_list_hit("Standard medical treatment", WORDS) and rc.short_list_hit("Placebo", WORDS)
    assert not rc.short_list_hit("Placebo-matched pembrolizumab", WORDS) and not rc.short_list_hit("Docetaxel", WORDS)
    assert len(rc.load_name_words()["not_a_drug_exact"]) <= 12


def test_ask_name_maps_model_verdict_and_unsure_on_garbage(monkeypatch):
    import core_engine.cloud_api_client as cac

    monkeypatch.setattr(cac, "qwen_extract_structured", lambda prompt, system_prompt="": {"verdict": "NO", "reason": "对照"})
    assert rc.ask_name("diet")["verdict"] == "not_drug_name"
    monkeypatch.setattr(cac, "qwen_extract_structured", lambda prompt, system_prompt="": {"verdict": "maybe"})
    assert rc.ask_name("x")["verdict"] == "unsure"
    assert "标准治疗" in rc.NAME_PROMPT and "{name}" in rc.NAME_PROMPT


def test_merges_file_has_no_mil_merge_only_a_possibly_same_pair():
    spec = json.loads(rc.MERGES_FILE.read_text(encoding="utf-8"))
    assert spec["merges"] == []
    assert spec["possibly_same"][0]["drug"] == "drug:dev_code:MIL162" and spec["possibly_same"][0]["with"] == "drug:dev_code:MIL62"


def test_dirty_pattern_flags_lysates_adjuvant_and_truncated_codes_but_not_plain_codes():
    assert rc.DIRTY.search("H1299 Cell Lysates") and rc.DIRTY.search("Montanide ISA-51 VG Adjuvant") and rc.DIRTY.search("CP-945,598")
    assert not rc.DIRTY.search("HRS-7535")


# ── 批准文号 ────────────────────────────────────────────────────────
def cat(vid, approval, name_en="", name_cn="", ing=None):
    return {"version_id": vid, "extra": {"approval_no": approval, "name_en": name_en, "name_cn": name_cn, "ingredients": ing or [],
                                         "dosage_form": "片", "holder": "某药业"}}


def test_catalog_rows_match_english_name_exactly_and_collect_all_approval_numbers():
    rows = [ap.row_of(i) for i in (cat("v1", "国药准字H1", "Acetaminophen Tablets", "对乙酰氨基酚片"), cat("v2", "国药准字H2", "Acetaminophen"),
                                   cat("v3", "国药准字H3", "", "某中文药", ["Dapagliflozin"]), cat("v4", "", "Nothing"), cat("v5", "H5", "Unknown Drug"))]
    rows = [r for r in rows if r]
    assert len(rows) == 4  # 没有批准文号的不要
    got = ap.match_rows(rows, {"acetaminophen": "drug:name:acetaminophen", "dapagliflozin": "drug:name:dapagliflozin"}, WORDS)
    assert sorted(i["approval_no"] for i in got["drug:name:acetaminophen"]) == ["国药准字H1", "国药准字H2"]
    assert got["drug:name:dapagliflozin"][0]["approval_no"] == "国药准字H3" and "drug:name:unknown drug" not in got


def test_catalog_read_refuses_without_confirm_and_with_hold_file(tmp_path):
    cfg = {**gt.load_config(), "quiet_hold_file": str(tmp_path / "hold"), "page_interval_seconds": 0, "page_limit": 2}
    pages = [{"items": [cat("v1", "A1", "Drug A")], "next_cursor": "c1"}, {"items": [cat("v2", "A2", "Drug B")], "next_cursor": None}]
    calls = []

    def fetch(path, params):
        calls.append(params.get("cursor"))
        return pages[len(calls) - 1]

    with pytest.raises(gt.Refused):
        ap.read_catalog(cfg, False, fetch=fetch)
    (tmp_path / "hold").write_text("x")
    with pytest.raises(gt.Refused):
        ap.read_catalog(cfg, True, fetch=fetch)
    assert calls == []  # 两种拒绝都没发请求
    (tmp_path / "hold").unlink()
    rows, stat = ap.read_catalog(cfg, True, fetch=fetch, sleep=lambda s: None)
    assert len(rows) == 2 and stat["stopped"] == "done" and calls == [None, "c1"]


def test_extraction_fix_and_name_alias_lists_and_paren_aliases():
    spec = json.loads(rc.MERGES_FILE.read_text(encoding="utf-8"))
    assert spec["extraction_fixes"][0]["old"] == "drug:dev_code:CP945" and spec["extraction_fixes"][0]["new"] == "drug:dev_code:CP945598"
    assert set(spec["name_aliases"]) == {"drug:dev_code:BAY948862", "drug:dev_code:ONT380"}
    assert rc.paren_aliases("Finerenone (Kerendia, BAY94-8862)") == ["Kerendia", "BAY94-8862"]
    assert rc.paren_aliases("Tucatinib (ONT-380)") == ["ONT-380"] and rc.paren_aliases("SHR-A1811") == []
