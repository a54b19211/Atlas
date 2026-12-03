"""同一家公司并排面板（不连库的部分）：上市名单整名对上、哪几格比较、面板要两个对象。"""
import pytest

from core_engine import company_panels as CP
from core_engine import evidence_panels as P

LISTED = [{"name_cn": "百济神州有限公司", "name_en": "BeOne Medicines Ltd.", "aliases": ["BeiGene, Ltd."], "exchange": "HKEX", "code": "06160",
           "subsidiaries": []},
          {"name_cn": "某某药业股份有限公司", "name_en": "Mou Pharma", "aliases": [], "exchange": "SSE", "code": "600000", "subsidiaries": []}]


def test_listed_by_whole_name_or_alias_only():
    assert CP.listed_of("BeOne Medicines", LISTED) == ["港交所 06160（百济神州有限公司）"]
    assert CP.listed_of("BeiGene", LISTED) == ["港交所 06160（百济神州有限公司）"]  # 别名 BeiGene, Ltd. 去掉后缀后整名相同
    assert CP.listed_of("BeiGene USA", LISTED) == []  # 不做模糊
    assert CP.listed_of("某某药业股份有限公司", LISTED) == ["上交所 600000（某某药业股份有限公司）"]


def test_only_comparable_cells_are_marked():
    assert CP.cell_state("listed", ["港交所 06160"], ["港交所 06160"]) == "same"
    assert CP.cell_state("applicant", ["甲公司"], ["乙公司"]) == "differ"
    assert CP.cell_state("key43", [], ["x"]) == "missing"
    assert CP.cell_state("trials", ["3"], ["5"]) == "only" and CP.cell_state("name", ["a"], ["b"]) == "only"
    assert [k for k, _ in CP.LABELS][:2] == ["name", "name_type"]


def test_same_company_panel_needs_both_sides():
    with pytest.raises(ValueError):
        P.panel("same_company", "org:registry_name:x")
    assert P.panel("other", "org:registry_name:x")["unsupported"] is True
