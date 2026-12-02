"""人的姓名不上页面（项目经理 12-02）：申办方判个人的规则、图里同靶点的申办方、对象页的程序记录。不连库。"""
from core_engine import graph_query as gq
from core_engine import object_page as op
from core_engine import person_names as pn


def test_registry_class_wins_when_written():
    assert pn.is_person("Novo Nordisk", "INDUSTRY") is False  # 原件写了是企业：照类型
    assert pn.is_person("Anything Goes Here", "INDIV") is True
    assert pn.is_person("Northwell Health", "OTHER") is False
    assert pn.is_person("Morten Frost", "OTHER") is True  # “其他”类里也有个人：照保守规则
    assert pn.is_person("Morten Frost", "UNKNOWN") is True


def test_conservative_rule_hides_people_and_keeps_institutions():
    for name in ("Morten Frost", "Nicholas Skertich", "Maria de la Cruz", "J. R. Smith", "Dr. Ahmed Ali", "Ahmed Abdelaziz Ahmed Mohamed",
                 "Jane Doe, MD", "张三", "欧阳明华"):
        assert pn.is_person(name), name
    for name in ("GlaxoSmithKline", "Hoffmann-La Roche", "Steno Diabetes Center Copenhagen", "Zealand Pharma", "Bispebjerg Hospital",
                 "Amsterdam UMC, location VUmc", "Leiden University Medical Center", "Chia Tai Tianqing Pharmaceutical Group Co., Ltd.",
                 "Novo Nordisk A/S", "山东新华制药股份有限公司", "北京协和医院", "AstraZeneca", "", None):
        assert not pn.is_person(name), name
    assert pn.shown("Morten Frost") == pn.MASK == "个人申办（姓名不显示）"
    assert pn.shown("AstraZeneca") == "AstraZeneca"


def test_same_target_sponsors_hide_names_but_keep_the_count():
    trials = [{"sponsor": "Morten Frost"}, {"sponsor": "Nicholas Skertich", "sponsor_class": "INDIV"}, {"sponsor": "AstraZeneca"},
              {"sponsor": "AstraZeneca"}, {"sponsor": None}]
    got = gq.masked_sponsors(trials)
    assert got == ["AstraZeneca", pn.MASK, pn.MASK]  # 两个不同的个人各占一行
    assert "Morten" not in str(got) and "Skertich" not in str(got)


def test_program_records_are_not_labelled_official():
    assert op.method_label("registry", {"state": "created"}, "org.batch_state") == "程序记的"
    assert op.method_label("registry", {"status": "new"}, "drug.identity") == "程序记的"
    assert op.method_label("registry", {"text": "片剂"}, "trial.phase") == "官方登记"
    assert op.method_label("reviewed", {}, "drug.identity") == "人复核的"
    assert op.label_of("org.batch_state") == ("写入记录", "程序记录")
    assert op.GROUP_ORDER[-1] == "程序记录"  # 不当默认的那一类


class _Conn:
    """只够 mask_people 用的假连接：申办方表里查不到类型。"""

    def execute(self, *a, **k):
        return []


def test_mask_people_on_a_page():
    out = {"kind": "org", "name": "Morten Frost",
           "claims": {"own": {"items": [{"label": "申办方", "text": "Nicholas Skertich"}, {"label": "试验阶段", "text": "三期"}]}, "about": None,
                      "conflicts": []},
           "links": [{"kind": "org", "items": [{"ref": "org:registry_name:x", "name": "Jane Doe"}, {"ref": "org:registry_name:y", "name": "AstraZeneca"}]}],
           "unmatched": [{"kind": "可能是同一家，待人核", "text": "Morten Frost：…", "ref": "org:registry_name:z"}]}
    op.mask_people(_Conn(), out)
    assert out["name"] == pn.MASK and out["claims"]["own"]["items"][0]["text"] == pn.MASK and out["claims"]["own"]["items"][1]["text"] == "三期"
    assert [i["name"] for i in out["links"][0]["items"]] == [pn.MASK, "AstraZeneca"]
    assert out["unmatched"] == []
