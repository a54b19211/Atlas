"""待判列表的分档、对得平的计数、43 家标（不连库）。"""
import json

import pytest

from core_engine import judgments as J
from core_engine import key43 as K


def row(kind, i, **kw):
    return {"kind": kind, "object": {"id": f"x:{kind}:{i}", "name": f"n{i}"}, "other": None, **kw}


def pool():
    rows = [row("country", 1), row("country", 2), row("same_drug", 3), row("not_drug_name", 4), row("same_company", 5),
            row("drug_link", 6, tier=0), row("drug_link", 7, tier=3), row("drug_link", 8, tier=2, teacher_only=True),
            row("drug_link", 9, tier=4, teacher_only=True), row("drug_link", 10, tier=4), row("drug_link", 11, tier=4)]
    for r in rows:
        r["bucket"] = J.bucket_of(r)
    return rows


def test_buckets_follow_the_student_rule():
    rows = pool()
    assert [r["bucket"] for r in rows] == ["student_ready"] * 4 + ["teacher_ready", "student_ready", "student_ready", "teacher_only", "teacher_only",
                                                                     "held_tier4", "held_tier4"]
    assert [r["object"]["id"] for r in J.for_audience(rows, "student")] == [r["object"]["id"] for r in rows if r["bucket"] == "student_ready"]


def test_tally_balances_and_says_so():
    t = J.tally(pool())
    assert (t["total"], t["actionable"], t["held"]) == (11, 9, 2)
    assert t["by_bucket"] == {"student_ready": 6, "teacher_only": 2, "teacher_ready": 1, "held_tier4": 2}
    assert t["actionable_by_kind"] == {"country": 2, "same_drug": 1, "not_drug_name": 1, "same_company": 1, "drug_link": 4}
    assert t["equations"]["total"]["ok"] and t["equations"]["kinds"]["ok"]
    assert t["equations"]["total"]["text"] == "总数 11 ＝ 可判 9 ＋ 不发给学生的 2"
    assert t["equations"]["kinds"]["text"] == "各类可判 2 ＋ 1 ＋ 1 ＋ 1 ＋ 4 ＝ 可判 9"
    assert t["drug_link_tiers"]["4"] == {"label": J.TIER_LABEL[4], "student_ready": 0, "teacher_only": 1, "held_tier4": 2}
    broken = pool()
    broken[0]["bucket"] = "nowhere"  # 一条没归档：等式就不平，接口照实说
    assert J.tally(broken)["equations"]["total"]["ok"] is False


def test_filters_by_bucket_tier_and_key43():
    rows = pool()
    rows[0]["priority_tags"] = [{"tag": "key43", "level": "事实"}]
    assert [r["object"]["id"] for r in J.filter_rows(rows, "key43")] == ["x:country:1"]
    assert len(J.filter_rows(rows, "held_tier4")) == 2 and len(J.filter_rows(rows, tier=4)) == 3
    assert len(J.filter_rows(rows, "teacher_only", tier=2)) == 1
    with pytest.raises(J.JudgmentError):
        J.filter_rows(rows, "nope")


def companies(tmp_path):
    lst = tmp_path / "key43.txt"
    lst.write_text("序号,企业名称,层级\n1,江苏恒瑞医药股份有限公司,龙头企业\n2,翰森药业集团有限公司,龙头企业\n12,仁景(苏州)生物科技有限公司,专精特新\n",
                   encoding="utf-8")
    al = tmp_path / "a.json"
    al.write_text(json.dumps({"companies": {"翰森药业集团有限公司": {"legal": ["翰森製藥集團有限公司"], "verified": [], "candidate": []}}},
                             ensure_ascii=False), encoding="utf-8")
    return K.load(lst, al)


def test_key43_fact_only_for_legal_names_else_candidate(tmp_path):
    cs = companies(tmp_path)
    exact, normed = K.lookup(cs)
    assert K.match("江苏恒瑞医药股份有限公司", exact, normed) == ("江苏恒瑞医药股份有限公司", "事实")
    assert K.match("翰森製藥集團有限公司", exact, normed) == ("翰森药业集团有限公司", "事实")     # 法人全称
    assert K.match("翰森药业集团有限公司", exact, normed) == ("翰森药业集团有限公司", "候选")     # 名单写法和法人全称不同
    assert K.match("仁景（苏州）生物科技有限公司", exact, normed) == ("仁景(苏州)生物科技有限公司", "候选")  # 全角括号：规范化才对上
    assert K.match("江苏恒瑞医药 股份有限公司", exact, normed)[1] == "候选"
    assert K.match("jiangsu hengrui medicine", exact, normed) is None  # 英文申办方不算
    assert "仁景（苏州）生物科技有限公司" in K.strings(cs) and "仁景(苏州)生物科技有限公司" in K.strings(cs)
    assert K.load(tmp_path / "missing.txt") == []


def test_tag_rows_marks_orgs_by_name_and_drugs_by_applicant(tmp_path):
    cs = companies(tmp_path)
    rows = [{"kind": "same_company", "object": {"id": "org:cn_name:a", "name": "其他公司"}, "other": {"id": "org:cn_name:b", "name": "江苏恒瑞医药股份有限公司"}},
            {"kind": "drug_link", "object": {"id": "drug:dev_code:SHR1", "name": "SHR1"}, "other": None},
            {"kind": "country", "object": {"id": "org:registry_name:x", "name": "X Pharma"}, "other": None}]
    hits = {"drug:dev_code:SHR1": {"tag": "key43", "company": "翰森药业集团有限公司", "level": "候选", "via": "受理表申请人", "written": "翰森药业集团有限公司"}}
    K.tag_rows(rows, hits, cs)
    assert rows[0]["priority_tags"][0]["level"] == "事实" and rows[0]["priority_tags"][0]["via"] == "对象名"
    assert rows[1]["priority_tags"] == [hits["drug:dev_code:SHR1"]] and rows[2]["priority_tags"] == []
    assert K.better({"level": "候选"}, {"level": "事实"}) == {"level": "事实"}
