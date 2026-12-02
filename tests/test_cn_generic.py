"""core_engine/cn_generic.py（M61）：中文名清洗、英文键、取对子、分组（盐的并行证据、拼写变体）、落药对象（同锚点、两个锚点、一名多药、已有对象优先）、
括号代号对子、查找（中文主名、英文通用名补充条）、三条路合并（M20 的 reg.drug）、写库可重复。

数据库是临时测试库 atlas_test_<随机>（同 test_objects_reset.py，真库一行不碰）；M52 的解析函数换成替身，fabric 不联网。"""
from pathlib import Path

import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

from core_engine import cn_generic as cg
from core_engine import objects, regulatory

VERSIONS = Path(__file__).resolve().parents[1] / "migration" / "versions"
CFG = cg.load_words()


def pair(cn, en, source="cde_hymlj", record="r1", **kw):
    return {"source": source, "record": record, "version_id": "v-" + record, "cn": cn, "en": en, "quote": f"{cn}\n{en}", **kw}


def fake_resolver(table):
    """键 → (状态, 锚点)。没写的键当新药。"""
    def resolve(key, raw=""):
        status, anchor = table.get(key, ("new", "new"))
        ident = {"status": "matched" if status == "matched" else status, "anchor": {"type": "new"}, "reason": "", "matched_name": key, "candidates": []}
        return {"status": status, "anchor_id": anchor, "identity": ident, "result": {"identity": ident, "method": "registry"}}
    return resolve


# ── 中文名清洗 ────────────────────────────────────────────────────────
def test_the_three_acceptance_drugs_are_cleaned_to_the_main_name():
    a = cg.cn_clean("阿托伐他汀钙片", CFG)
    assert (a["full"], a["main"], a["salt"], a["forms"]) == ("阿托伐他汀钙", "阿托伐他汀", "钙", ["片"])
    o = cg.cn_clean("甲磺酸奥希替尼片", CFG)
    assert (o["full"], o["main"], o["salt"]) == ("甲磺酸奥希替尼", "奥希替尼", "甲磺酸")
    c = cg.cn_clean("注射用卡瑞利珠单抗", CFG)
    assert (c["full"], c["main"], c["salt"], c["forms"]) == ("卡瑞利珠单抗", "卡瑞利珠单抗", None, ["注射用(头)"])


def test_strength_parentheses_and_form_chains_are_removed():
    r = cg.cn_clean("盐酸二甲双胍缓释片(Ⅱ) 0.5g", CFG)
    assert r["main"] == "二甲双胍" and r["salt"] == "盐酸" and r["forms"] == ["缓释片"] and r["strength"] and r["paren"]
    assert cg.cn_clean("替罗非班氯化钠注射液", CFG)["main"] == "替罗非班"  # 预混溶媒当剂型去掉


def test_inorganic_names_and_short_remainders_are_not_split():
    assert cg.cn_clean("氯化钠注射液", CFG)["main"] == "氯化钠"
    assert cg.cn_clean("碳酸氢钠片", CFG)["salt"] is None
    assert cg.cn_clean("丙戊酸钠片", CFG)["main"] == "丙戊酸"
    assert cg.cn_clean("硝酸甘油片", CFG)["main"] == "硝酸甘油"  # 硝酸不在成盐词表里
    assert cg.cn_clean("阿魏酸哌嗪片", CFG)["main"] == "阿魏酸哌嗪"


def test_flags_combo_not_drug_code_and_char_variants():
    assert "combo" in cg.cn_clean("复方氨基酸注射液", CFG)["flags"]
    assert "combo" in cg.cn_clean("阿泰特韦片/利托那韦片组合包装", CFG)["flags"]
    assert "not_drug" in cg.cn_clean("腹膜透析液", CFG)["flags"]
    assert "has_code" in cg.cn_clean("HL40626S片", CFG)["flags"]
    assert cg.cn_clean("地尔硫䓬片", CFG)["main"] == cg.cn_clean("地尔硫卓片", CFG)["main"]


# ── 英文键 ────────────────────────────────────────────────────────────
def test_english_key_drops_forms_and_salts_but_not_inorganic_names():
    assert cg.en_info("Atorvastatin Calcium Tablets") == {"key": "atorvastatin", "has_salt": True, "combo": False}
    assert cg.en_info("Osimertinib Mesylate Tablets")["key"] == "osimertinib"
    assert cg.en_info("Osimertinib")["has_salt"] is False
    assert cg.en_info("Camrelizumab for Injection")["key"] == "camrelizumab"
    assert cg.en_info("Sodium Chloride Injection")["key"] == "sodium chloride"
    assert cg.en_info("Ezetimibe and Atorvastatin Calcium Tablets")["combo"] is True
    assert cg.en_info("sildenafil orodispersible")["key"] == "sildenafil orodispersible"  # 认不得的修饰词留着，交给 M52


# ── 取对子 ────────────────────────────────────────────────────────────
def test_pairs_from_the_two_fabric_sources():
    ctr = {"source_id": "cde_ctr", "source_record_id": "CTR1", "version_id": "v1", "clean_text": "**药物名称**: X片 / 曾用名:IDRX-42\n",
           "facts": {"extra": {"trial_drugs": [{"name_cn": "注射用卡瑞利珠单抗", "name_en": "Camrelizumab for Injection"}, {"name_cn": "无英文", "name_en": ""}]}}}
    got = cg.pairs_from_item(ctr)
    assert [(p["cn"], p["en"], p["en_alias"]) for p in got] == [("注射用卡瑞利珠单抗", "Camrelizumab for Injection", "IDRX-42")]
    hy = {"source_id": "cde_hymlj", "source_record_id": "h1", "version_id": "v2",
          "facts": {"extra": {"name_cn": "阿托伐他汀钙片", "name_en": "Atorvastatin Calcium Tablets", "approval_no": "国药准字H1", "approved_on": "2025-04-08"}}}
    p = cg.pairs_from_item(hy)[0]
    assert p["approval_no"] == "国药准字H1" and p["source"] == "cde_hymlj" and p["version_id"] == "v2"


def test_prepare_skips_bad_pairs_with_a_reason():
    skip = lambda cn, en: cg.prepare(pair(cn, en), CFG)["skip"]  # noqa: E731
    assert skip("阿托伐他汀钙片", "NA") == "bad_pair"
    assert skip("HL40626S片", "HL40626S Tablet") == "skipped_code_name"
    assert skip("复方氨基酸注射液", "Compound Amino Acid Injection") == "skipped_combo"
    assert skip("依折麦布阿托伐他汀钙片", "Ezetimibe and Atorvastatin Calcium Tablets") == "skipped_combo"
    assert skip("腹膜透析液", "Peritoneal Dialysis Solution") == "skipped_not_drug"
    assert skip("阿托伐他汀钙片", "阿托伐他汀") == "bad_pair"
    assert skip("阿托伐他汀钙片", "Atorvastatin Calcium Tablets") is None


def test_bracket_code_pairs_from_acceptance_names():
    got = cg.bracket_pairs({"注射用德曲妥珠单抗(DS-8201a)": {"version_id": "va", "record": "CXSL1"}, "乙型肝炎疫苗(rDNA)": {}, "复方RY2乳膏": {}})
    assert [(p["cn"], p["code"]) for p in got] == [("注射用德曲妥珠单抗", "DS8201A")]


# ── 分组、变体、落药对象 ──────────────────────────────────────────────
def test_salt_is_split_only_when_an_english_side_shows_a_salt():
    ps = [cg.prepare(pair("甲磺酸奥希替尼片", "Osimertinib", source="cde_ctr", record="a"), CFG),
          cg.prepare(pair("甲磺酸奥希替尼片", "Osimertinib Mesylate Tablets", record="b"), CFG)]
    g = cg.group_pairs(ps)
    assert list(g) == ["奥希替尼"] and g["奥希替尼"]["salt"] == "甲磺酸"
    only = cg.group_pairs([cg.prepare(pair("甲磺酸奥希替尼片", "Osimertinib"), CFG)])
    assert list(only) == ["甲磺酸奥希替尼"]  # 没有盐的并行证据：不拆
    both = cg.group_pairs([cg.prepare(pair("阿托伐他汀钙片", "Atorvastatin Calcium Tablets", record="a"), CFG),
                           cg.prepare(pair("阿托伐他汀片", "Atorvastatin Tablets", record="b"), CFG)])
    assert list(both) == ["阿托伐他汀"] and len(both["阿托伐他汀"]["pairs"]) == 2


def test_official_spelling_mistakes_merge_into_the_majority_key():
    ps = [cg.prepare(pair("阿托伐他汀钙片", en, record=str(i)), CFG) for i, en in
          enumerate(["Atorvastatin Calcium Tablets", "atorvastatin calcium tablets", "Atorvastain Calcium Tablets"])]
    g = cg.group_pairs(ps)["阿托伐他汀"]
    assert cg.merge_variants(g)["atorvastain"] == "atorvastatin"


EXISTING = {"objects": set(), "by_anchor": {}}


def test_group_with_one_anchor_is_matched_and_a_new_name_creates_a_name_object():
    groups = cg.group_pairs([cg.prepare(pair("阿托伐他汀钙片", "Atorvastatin Calcium Tablets"), CFG),
                             cg.prepare(pair("注射用卡瑞利珠单抗", "Camrelizumab for Injection", source="cde_ctr", record="c"), CFG)])
    out = cg.resolve_groups(groups, fake_resolver({"atorvastatin": ("matched", "skeleton:CHEMBL1487")}), EXISTING)
    assert out["阿托伐他汀"]["status"] == "matched" and out["阿托伐他汀"]["object_id"] == "drug:name:atorvastatin"
    assert out["卡瑞利珠单抗"]["status"] == "new" and out["卡瑞利珠单抗"]["object_id"] == "drug:name:camrelizumab"
    index = cg.cn_index(out)
    assert set(index) == {"阿托伐他汀", "卡瑞利珠单抗"} and index["阿托伐他汀"]["pair"]["source"] == "cde_hymlj"


def test_two_spellings_with_the_same_anchor_are_not_a_conflict_but_different_anchors_go_to_review():
    ps = [cg.prepare(pair("头孢氨苄胶囊", "Cefalexin Capsules", record="a"), CFG), cg.prepare(pair("头孢氨苄胶囊", "Cephalexin Capsules", record="b"), CFG)]
    same = cg.resolve_groups(cg.group_pairs(ps), fake_resolver({"cefalexin": ("matched", "skeleton:X"), "cephalexin": ("matched", "skeleton:X")}), EXISTING)
    assert same["头孢氨苄"]["status"] == "matched"
    diff = cg.resolve_groups(cg.group_pairs(ps), fake_resolver({"cefalexin": ("matched", "skeleton:X"), "cephalexin": ("matched", "skeleton:Y")}), EXISTING)
    assert diff["头孢氨苄"]["status"] == "pending_multi" and len(set(diff["头孢氨苄"]["objects"].values())) == 2
    human = cg.resolve_groups(cg.group_pairs(ps[:1]), fake_resolver({"cefalexin": ("human", "human")}), EXISTING)
    assert human["头孢氨苄"]["status"] == "pending_ambiguous_en"


def test_an_existing_object_is_reused_by_name_or_by_anchor():
    groups = cg.group_pairs([cg.prepare(pair("甲磺酸奥希替尼片", "Osimertinib Mesylate Tablets"), CFG)])
    by_name = cg.resolve_groups(groups, fake_resolver({"osimertinib": ("matched", "skeleton:S")}), {"objects": {"drug:name:osimertinib"}, "by_anchor": {}})
    assert by_name["奥希替尼"]["object_id"] == "drug:name:osimertinib"
    groups = cg.group_pairs([cg.prepare(pair("甲磺酸奥希替尼片", "Osimertinib Mesylate Tablets"), CFG)])
    by_anchor = cg.resolve_groups(groups, fake_resolver({"osimertinib": ("matched", "skeleton:S")}), {"objects": set(), "by_anchor": {"skeleton:S": "drug:name:osimertinib mesylate"}})
    assert by_anchor["奥希替尼"]["object_id"] == "drug:name:osimertinib mesylate"


# ── 查找（受理号、名单用）────────────────────────────────────────────
def test_lookup_by_cn_main_then_full_and_english_supplement_only_when_matched():
    index = {"阿托伐他汀": {"object_id": "drug:name:atorvastatin", "cn_main": "阿托伐他汀", "pair": {"source": "cde_hymlj", "record": "r", "en": "x"}},
             "甲磺酸奥希替尼": {"object_id": "drug:name:osimertinib", "cn_main": "甲磺酸奥希替尼", "pair": {}}}
    en = fake_resolver({"daraxonrasib": ("matched", "skeleton:D"), "mystery": ("new", "new")})
    lk = cg.Lookup(index, CFG, en, EXISTING)
    assert lk.find("阿托伐他汀钙片")["object_id"] == "drug:name:atorvastatin"
    assert lk.find("甲磺酸奥希替尼片")["object_id"] == "drug:name:osimertinib"  # 带盐的键
    assert lk.find("某个没有官方对子的药片") is None  # 没有官方对子的一条不对
    assert lk.find("复方氨基酸注射液") is None
    hit = lk.find("Daraxonrasib片")
    assert hit["via"] == "en_generic" and hit["object_id"] == "drug:name:daraxonrasib" and "drug:name:daraxonrasib" in lk.new_en
    assert lk.find("Mystery片") is None  # 英文名没对上骨架：补充条不新建
    assert lk("阿托伐他汀钙片") == {"drug:name:atorvastatin": "阿托伐他汀钙片"}


# ── 三条路合并（M20）─────────────────────────────────────────────────
def test_combine_routes_is_unchanged_for_two_routes_and_extends_to_three():
    a, b = {"d1": "SHR-A1811"}, {"d1": "x"}
    values, diff = regulatory.combine_routes({"dev_code": a, "application": b})
    assert values == [{"object_id": "d1", "name": "SHR-A1811", "via": ["dev_code", "application"], "agree": True}] and diff is None
    values, diff = regulatory.combine_routes({"dev_code": {"d1": "n"}, "application": {"d2": "m"}})
    assert [v["agree"] for v in values] == [False, False] and diff == {"dev_code": ["d1"], "application": ["d2"]}
    values, diff = regulatory.combine_routes({"dev_code": {"d1": "n"}, "cn_generic": {"d1": "n"}})
    assert values[0]["via"] == ["dev_code", "cn_generic"] and values[0]["agree"] is True
    values, diff = regulatory.combine_routes({"dev_code": {"d1": "n"}, "application": {"d1": "n"}, "cn_generic": {"d3": "z"}})
    assert diff == {"dev_code": ["d1"], "application": ["d1"], "cn_generic": ["d3"]}
    values, diff = regulatory.combine_routes({"cn_generic": {"d3": "z"}})
    assert values == [{"object_id": "d3", "name": "z", "via": ["cn_generic"]}] and diff is None


def test_regulatory_plan_takes_a_third_route_from_the_chinese_name():
    item = {"source_id": "cde_gs", "source_record_id": "r9", "version_id": "v9", "facts": {"structured": {
        "category": "优先审评品种", "publish_date": "2026-11-12", "fields": {"药品名称": "注射用卡瑞利珠单抗", "受理号": "无"}, "raw": {}}}}
    plan = regulatory.regulatory_plan(item, set(), {}, cn_lookup=lambda name: {"drug:name:camrelizumab": name})
    drug = [c for c in plan["claims"] if c["predicate"] == "reg.drug"]
    assert [c["value"]["via"] for c in drug] == [["cn_generic"]] and plan["stats"]["route_c"] is True
    assert [c for c in regulatory.regulatory_plan(item, set(), {})["claims"] if c["predicate"] == "reg.drug"] == []  # 不给查找函数，行为和 M20 一样


# ── 库：写入可重复（A5）──────────────────────────────────────────────
@pytest.fixture
def cengine(engine):  # noqa: F811
    with engine.begin() as conn:
        for name in ("V027__application.sql", "V024__regulatory.sql", "V063__cn_generic.sql"):
            conn.exec_driver_sql((VERSIONS / name).read_text(encoding="utf-8"))
    return engine


def n_claims(eng):
    with eng.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM atlas_claims")).scalar(), conn.execute(text("SELECT count(*) FROM atlas_cn_pairs")).scalar()


def test_apply_writes_names_pairs_and_application_links_and_a_second_run_adds_nothing(cengine):
    prepared = [cg.prepare(pair("阿托伐他汀钙片", "Atorvastatin Calcium Tablets"), CFG),
                cg.prepare(pair("头孢氨苄胶囊", "Cefalexin Capsules", record="a"), CFG), cg.prepare(pair("头孢氨苄胶囊", "Cephalexin Capsules", record="b"), CFG),
                cg.prepare(pair("阿托伐他汀钙片", "NA", record="z"), CFG)]
    resolver = fake_resolver({"atorvastatin": ("matched", "skeleton:A"), "cefalexin": ("matched", "skeleton:X"), "cephalexin": ("matched", "skeleton:Y")})
    app = "application:cde_accept:CYHS2600001"
    with cengine.begin() as conn:
        objects._upsert_object(conn, {"object_id": app, "kind": "application", "id_scheme": "cde_accept", "id_value": "CYHS2600001", "name": "阿托伐他汀钙片"})
        objects.append_claim(conn, {"subject_id": app, "predicate": "app.drug_name", "value": "阿托伐他汀钙片", "quote": "q", "method": "registry", "version_id": "va"})
        objects.append_claim(conn, {"subject_id": app, "predicate": "app.drug_type", "value": "化药", "quote": "q", "method": "registry", "version_id": "va"})
        for k in ("cefalexin", "cephalexin"):  # 不再替"一名多药"新建药对象：待人核的对子只在两边药对象都已存在时才写
            objects._upsert_object(conn, {"object_id": f"drug:name:{k}", "kind": "drug", "id_scheme": "name", "id_value": k, "name": k})
    snapshots = []
    for _ in range(2):
        groups = cg.resolve_groups(cg.group_pairs(prepared), resolver, EXISTING)
        lookup = cg.Lookup(cg.cn_index(groups), CFG, None, EXISTING)
        with cengine.begin() as conn:
            cg.write_pairs_table(conn, groups, prepared)
            cg.write_drug_claims(conn, groups)
            stat = cg.link_applications(conn, lookup, True)
        snapshots.append(n_claims(cengine))
    assert snapshots[0] == snapshots[1]  # 重复跑不多出说法和对子行
    with cengine.connect() as conn:
        names = conn.execute(text("SELECT subject_id, value->>'name', value->>'salt' FROM atlas_claims WHERE predicate='drug.name_cn'")).all()
        assert [tuple(r) for r in names] == [("drug:name:atorvastatin", "阿托伐他汀", "钙")]
        assert conn.execute(text("SELECT value->>'object_id' FROM atlas_claims WHERE predicate='app.drug_cn' AND subject_id=:a"), {"a": app}).scalar() == "drug:name:atorvastatin"
        status = dict(conn.execute(text("SELECT en_raw, status FROM atlas_cn_pairs")).all())
        assert status["Atorvastatin Calcium Tablets"] == "matched" and status["Cefalexin Capsules"] == "pending_multi" and status["NA"] == "bad_pair"
        assert conn.execute(text("SELECT count(*) FROM atlas_claims WHERE predicate='drug.possibly_same'")).scalar() == 2  # 两个药对象各一条待人核
    assert stat.get("app.drug_cn", 0) == 0 and stat["linked_cn_generic"] == 1  # 第二轮没有新增，但还是对上了


def test_application_differing_from_the_dev_code_route_keeps_both_and_writes_a_diff(cengine):
    app = "application:cde_accept:CXHL2600002"
    index = {"阿托伐他汀": {"object_id": "drug:name:atorvastatin", "cn_main": "阿托伐他汀", "pair": {}}}
    with cengine.begin() as conn:
        objects._upsert_object(conn, {"object_id": app, "kind": "application", "id_scheme": "cde_accept", "id_value": "CXHL2600002", "name": "x"})
        objects.append_claim(conn, {"subject_id": app, "predicate": "app.drug_name", "value": "阿托伐他汀钙片", "quote": "q", "method": "registry", "version_id": "va"})
        objects.append_claim(conn, {"subject_id": app, "predicate": "app.drug", "value": {"object_id": "drug:dev_code:X1", "name": "X1"}, "quote": "q", "method": "registry", "version_id": "va"})
        stat = cg.link_applications(conn, cg.Lookup(index, CFG, None, EXISTING), True)
    assert stat["differ"] == 1 and stat["app.drug_diff"] == 1
    with cengine.connect() as conn:
        diff = conn.execute(text("SELECT value FROM atlas_claims WHERE predicate='app.drug_diff'")).scalar()
    assert diff == {"app_drug": ["drug:dev_code:X1"], "cn_generic": ["drug:name:atorvastatin"]}


def test_v063_is_repeatable(cengine):
    with cengine.begin() as conn:
        conn.exec_driver_sql((VERSIONS / "V063__cn_generic.sql").read_text(encoding="utf-8"))


# ── 官方原件里拼错的英文名：不建药对象，进待人核 ─────────────────────────
KNOWN = {10: ["prasterone"], 11: ["atorvastatin"]}


def typo_groups(en, records=("r1",)):
    ps = [cg.prepare(pair("普拉睾酮栓", en, record=r), CFG) for r in records]
    return cg.group_pairs(ps), cg.key_support(ps)


def test_a_single_source_name_close_to_a_known_name_is_a_suspected_typo_and_no_object_is_made():
    groups, support = typo_groups("Praetosterone vaginal suppository")
    out = cg.resolve_groups(groups, fake_resolver({}), EXISTING, KNOWN, support)["普拉睾酮"]
    assert out["status"] == "pending_typo" and out["object_id"] is None and "prasterone" in out["reason"]
    assert "普拉睾酮" not in cg.cn_index({"普拉睾酮": out})  # 查找里不会用它，受理号不会被对到一个错拼的药上
    assert cg.nearest_known("atorvastain", KNOWN) == ("atorvastatin", 1)
    assert cg.nearest_known("camrelizumab", KNOWN) is None and cg.nearest_known("abc", KNOWN) is None


def test_the_typo_rule_leaves_alone_names_with_two_sources_existing_objects_and_matched_drugs():
    groups, support = typo_groups("Praetosterone vaginal suppository", records=("r1", "r2"))
    assert cg.resolve_groups(groups, fake_resolver({}), EXISTING, KNOWN, support)["普拉睾酮"]["status"] == "new"  # 两处原件都这么写：不当拼错
    groups, support = typo_groups("Praetosterone vaginal suppository")
    have = {"objects": {"drug:name:praetosterone"}, "by_anchor": {}}
    assert cg.resolve_groups(groups, fake_resolver({}), have, KNOWN, support)["普拉睾酮"]["status"] == "new"  # 已经有这个药对象
    groups, support = typo_groups("Praetosterone vaginal suppository")
    assert cg.resolve_groups(groups, fake_resolver({"praetosterone": ("matched", "skeleton:P")}), EXISTING, KNOWN, support)["普拉睾酮"]["status"] == "matched"
    groups, support = typo_groups("Praetosterone vaginal suppository")
    assert cg.resolve_groups(groups, fake_resolver({}), EXISTING)["普拉睾酮"]["status"] == "new"  # 不给已知名字表就不判


# ── M68：中文名只连"认上的药"（最新认药说法是 matched），其余只出候选 ─────────────────────
LINKED = {"objects": {"drug:name:atorvastatin", "drug:name:newx"}, "by_anchor": {"skeleton:C1": "drug:name:atorvastatin"},
          "ok": {"drug:name:atorvastatin"}, "state": {"drug:name:atorvastatin": "matched", "drug:name:newx": "new", "drug:name:candy": "human"}}


def test_only_linked_drugs_are_targets_everything_else_is_a_candidate_and_nothing_is_written_for_it():
    ps = [cg.prepare(pair("阿托伐他汀钙片", "Atorvastatin Calcium Tablets"), CFG), cg.prepare(pair("某新药片", "Newx", record="r2"), CFG),
          cg.prepare(pair("某候选药片", "Candy", record="r3"), CFG)]
    out = cg.resolve_groups(cg.group_pairs(ps), fake_resolver({"atorvastatin": ("matched", "skeleton:C1"), "candy": ("matched", "skeleton:C2")}), LINKED)
    by = {g["pairs"][0]["en"]: g for g in out.values()}
    assert by["Atorvastatin Calcium Tablets"]["status"] == "matched" and by["Atorvastatin Calcium Tablets"]["object_id"] == "drug:name:atorvastatin"
    assert by["Newx"]["status"] == "candidate" and by["Newx"]["object_id"] is None and by["Newx"]["candidate_object"] == "drug:name:newx"  # 新药没认上：只出候选
    assert by["Candy"]["status"] == "candidate" and "认药状态" in by["Candy"]["reason"]
    idx = cg.cn_index(out)
    assert set(idx) == {"阿托伐他汀"}  # 候选不进查找表：受理号、名单连不上
    old = cg.resolve_groups(cg.group_pairs(ps[:2]), fake_resolver({"atorvastatin": ("matched", "skeleton:C1")}), EXISTING)
    assert {g["status"] for g in old.values()} <= {"matched", "new"}  # 旧口径（existing 没有 ok）行为不变


def test_english_supplement_lookup_only_finds_linked_drugs_and_never_creates_objects():
    index = {}
    lk = cg.Lookup(index, CFG, fake_resolver({"atorvastatin": ("matched", "skeleton:C1"), "candy": ("matched", "skeleton:C2")}), LINKED)
    assert lk.find("Atorvastatin")["object_id"] == "drug:name:atorvastatin"
    assert lk.find("Candy") is None and lk.find("Brandnew") is None and lk.new_en == {}
