"""core_engine/drug_recheck.py（M52 返工）：不连库的部分——M10 重判一个老路子药名、合并清单的格式。"""
import json

from core_engine import drug_recheck as rc


def test_m10_judge_passes_a_clean_name_and_rewrites_a_dose_variant():
    assert rc.m10_judge("Docetaxel") == ["drug:name:docetaxel"]
    assert rc.m10_judge("SHR-A1811") == ["drug:dev_code:SHRA1811"]
    assert rc.m10_judge("bi 764532 dose 2") == ["drug:name:bi 764532"]  # 带剂量的写法：M10 写成另一个对象，原对象判不过


def test_dirty_pattern_catches_truncated_codes_and_cell_lines_but_not_plain_codes():
    assert rc.DIRTY.search("ABC-123,") and rc.DIRTY.search("HEK293 cell line") and rc.DIRTY.search("Alum adjuvant")
    assert not rc.DIRTY.search("HRS-7535")


def test_known_merges_file_has_evidence_and_main_object_for_every_pair():
    spec = json.loads(rc.MERGES_FILE.read_text(encoding="utf-8"))["merges"]
    assert {"drug:dev_code:MIL162"} <= {d for m in spec for d in m["drugs"]}
    assert all(m["into"].startswith("drug:") and m["evidence"] for m in spec)
