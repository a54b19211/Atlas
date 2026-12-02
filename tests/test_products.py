"""上市产品（T1-06）：不碰数据库。三条目录集原件（主样本、复方反例、带剂型的商品名反例）照写法落层，和两个 ★ 函数的五样输出。"""
import json
from datetime import date

import pytest

from core_engine import product_functions as F
from core_engine import products as P

BATCH = "T1-06-test"


def item(vid, url, title, published, **extra):
    return {"version_id": vid, "source_id": "cde_hymlj", "source_record_id": url, "source_url": url, "title": title,
            "source_published_at": {"value": published, "precision": "day", "meaning": "site_publish_date"},
            "first_seen_at": "2026-12-01T03:36:46Z", "facts": {"role": "web_capture", "extra": extra}}


# 主样本：持有人和生产企业不是同一家
MAIN = item("v-main", "https://www.cde.org.cn/hymlj/detailPage/b24cdd8d1a65ab63bf6ab9d681a151c5", "尼莫地平片", "2026-10-15",
            holder="山东新华制药股份有限公司", name_cn="尼莫地平片", name_en="Nimodipine Tablets", strength="30mg", ingredient="尼莫地平",
            approval_no="国药准字H10910081", approved_on="2026-10-15", dosage_form="片剂", ingredients=["尼莫地平"], is_reference="否",
            manufacturer="新华制药（高密）有限公司", catalog_class="通过质量和疗效一致性评价的药品")
# 反例一：复方（一个批文两个成分）
COMBO = item("v-combo", "https://www.cde.org.cn/hymlj/detailPage/431e2a0b1043bce2ebc3b1088ff7cb5c", "注射用氨苄西林钠舒巴坦钠", "2023-03-11",
             holder="湖南科伦制药有限公司", name_cn="注射用氨苄西林钠舒巴坦钠", name_en="Ampicillin Sodium and Sulbactam Sodium for Injection",
             strength="1.50g（C16H19N3O4S 1.0g与C8H11NO5S 0.5g）", ingredient="氨苄西林钠；舒巴坦钠", approval_no="国药准字H20023473",
             approved_on="2023-03-11", dosage_form="注射剂", ingredients=["氨苄西林钠", "舒巴坦钠"], is_reference="否",
             manufacturer="湖南科伦制药有限公司", catalog_class="通过质量和疗效一致性评价的药品")
# 反例二：带剂型的商品名（利普卓 / LYNPARZA / 奥拉帕利片）
BRAND = item("v-brand", "https://www.cde.org.cn/hymlj/detailPage/0d8f06e7fa7e08c365d428aea6fc3727", "奥拉帕利片", "2018-08-22",
             holder="AstraZeneca AB", name_cn="奥拉帕利片", name_en="Olaparib Tablets", brand_cn="利普卓", brand_en="LYNPARZA", strength="150mg",
             ingredient="奥拉帕利", approval_no="H20180049", approved_on="2018-08-22", dosage_form="片剂", ingredients=["奥拉帕利"],
             is_reference="是", manufacturer="AbbVie Deutschland GmbH & Co. KG", catalog_class="进口原研药品")

SKEL = lambda code: {"status": "matched", "anchor": {"type": "skeleton", "id_value": code, "node_ids": [code]}, "method": "public_db", "audit": True}  # noqa: E731
IDENT = {
    "drug:name:nimodipine": SKEL("CHEMBL1428"), "drug:name:ampicillin": SKEL("CHEMBL174"), "drug:name:sulbactam": SKEL("CHEMBL403"),
    # 库里真实的样子：成分名 olaparib 待人核（对上不止一个），商品名 lynparza 反倒认上了底图——商品名不许拿来当成分
    "drug:name:olaparib": {"status": "human", "anchor": {"type": "human"}, "method": "registry", "audit": False},
    "drug:name:lynparza": SKEL("CHEMBL521686"),
}


def by(plan, pred, subject=None):
    return [c for c in plan["claims"] if c["predicate"] == pred and (subject is None or c["subject_id"] == subject)]


@pytest.fixture
def plan():
    return P.build_plan([MAIN, COMBO, BRAND], IDENT, BATCH)


def test_main_sample_one_product_two_roles_kept_apart(plan):
    pid = "product:approval_cn:国药准字H10910081"
    assert {o["object_id"] for o in plan["objects"]} >= {pid}
    obj = next(o for o in plan["objects"] if o["object_id"] == pid)
    assert (obj["kind"], obj["id_scheme"], obj["id_value"], obj["name"]) == ("product", "approval_cn", "国药准字H10910081", "尼莫地平片")
    holders, makers = by(plan, "product.holder", pid), by(plan, "product.manufacturer", pid)
    assert [c["value"]["name"] for c in holders] == ["山东新华制药股份有限公司"]
    assert [c["value"]["name"] for c in makers] == ["新华制药（高密）有限公司"]  # 名字里的括号照原样，不当分工
    for c in holders + makers:
        assert c["value"]["company"] == "公司未认准" and c["value"]["valid_from"] is None and c["value"]["valid_to"] is None
        assert c["version_id"] == "v-main" and c["method"] == "registry"
    assert holders[0]["quote"] == "上市许可持有人：山东新华制药股份有限公司" and holders[0]["value"]["at"] == "上市许可持有人"
    assert makers[0]["quote"] == "生产厂商：新华制药（高密）有限公司" and makers[0]["value"]["at"] == "生产厂商"
    [ing] = by(plan, "product.ingredient", pid)
    # 消歧总规矩：去剂型（Nimodipine Tablets → nimodipine）是程序规则，规则找到的只算候选
    assert ing["value"]["link"] == "missing" and "object_id" not in ing["value"]
    assert ing["value"]["candidate_refs"] == ["drug:name:nimodipine"]
    assert ing["value"]["found_by"] == "同条原件英文名去剂型/去盐后对上" and "CHEMBL1428" in ing["value"]["candidate_state"]
    attrs = {c["predicate"]: c["value"]["text"] for c in plan["claims"] if c["subject_id"] == pid and c["predicate"] in dict(P.ATTR_COLS).values()}
    assert attrs == {"product.dosage_form": "片剂", "product.strength": "30mg", "product.approval_date": "2026-10-15", "product.is_reference": "否",
                     "product.catalog_class": "通过质量和疗效一致性评价的药品"}


def test_combo_links_each_ingredient_and_does_not_merge(plan):
    pid = "product:approval_cn:国药准字H20023473"
    ings = by(plan, "product.ingredient", pid)
    assert [c["value"]["written"] for c in ings] == ["氨苄西林钠", "舒巴坦钠"]
    assert [c["value"]["link"] for c in ings] == ["missing", "missing"]  # 拆段、去盐是规则：只当候选
    assert [c["value"]["candidate_refs"] for c in ings] == [["drug:name:ampicillin"], ["drug:name:sulbactam"]]
    assert all(c["value"]["found_by"] == "同条原件英文名按“and”拆段、去剂型/去盐后对上" for c in ings)
    assert all(c["value"]["of"] == 2 for c in ings)
    texts = json.dumps([c["value"] for c in ings], ensure_ascii=False)
    assert "氨苄西林钠舒巴坦钠" not in texts  # 不并成一个“复方成分”
    assert len([o for o in plan["objects"] if o["object_id"] == pid]) == 1  # 一个批文一个产品


def test_brand_with_dosage_form_lands_as_product_alias_not_ingredient(plan):
    pid = "product:approval_cn:H20180049"
    aliases = {(c["value"]["kind"], c["value"]["text"]) for c in by(plan, "product.alias", pid)}
    assert aliases == {("商品名", "利普卓"), ("商品名（英文）", "LYNPARZA"), ("药品名称（带剂型）", "奥拉帕利片"), ("药品名称（英文，带剂型）", "Olaparib Tablets")}
    [ing] = by(plan, "product.ingredient", pid)
    assert ing["value"]["written"] == "奥拉帕利"
    assert ing["value"]["link"] == "missing" and "object_id" not in ing["value"]  # 成分名待人核：不硬连
    assert ing["value"]["candidate_refs"] == ["drug:name:olaparib"]
    assert "lynparza" not in json.dumps(ing["value"]).lower()  # 认上了底图的商品名药对象也不拿来当成分
    for c in plan["claims"]:
        if c["subject_id"] == pid and c["predicate"] == "product.ingredient":
            assert c["value"]["written"] not in ("利普卓", "LYNPARZA", "奥拉帕利片")
    assert by(plan, "product.holder", pid)[0]["value"]["name"] == "AstraZeneca AB"
    assert by(plan, "product.manufacturer", pid)[0]["value"]["name"] == "AbbVie Deutschland GmbH & Co. KG"


def test_only_the_english_name_as_written_links():
    it = item("v", "u", "t", "2020-01-01", name_cn="尼莫地平", name_en="Nimodipine", ingredient="尼莫地平", approval_no="H1", holder="甲", manufacturer="乙")
    [ing] = by(P.build_plan([it], IDENT, BATCH), "product.ingredient")
    assert ing["value"]["link"] == "linked" and ing["value"]["object_id"] == "drug:name:nimodipine"
    assert ing["value"]["basis"].startswith("同条原件英文名原样对上") and "公开药物库编号" in ing["value"]["basis"]


def test_origin_and_skeleton_marks_on_claims():
    it = item("v", "u", "t", "2020-01-01", name_cn="尼莫地平", name_en="Nimodipine", ingredient="尼莫地平", approval_no="H1", holder="甲", manufacturer="乙")
    plan = P.build_plan([it], IDENT, BATCH)
    [ing] = by(plan, "product.ingredient")
    assert (ing["value"]["origin"], ing["value"]["skeleton"]) == ("public_db", "骨架内")  # 连上、依据是公开药物库编号
    assert {c["value"]["origin"] for c in plan["claims"] if c["predicate"] != "product.ingredient"} == {"official"}
    reviewed = {"drug:name:nimodipine": {**SKEL("CHEMBL1428"), "method": "reviewed"}}
    assert by(P.build_plan([it], reviewed, BATCH), "product.ingredient")[0]["value"]["origin"] == "human"
    # 底图里没有的药（认药新建的、或只对上 NCI 编号的）：骨架外；认药没认准的不下结论
    assert P.skeleton_state("d", {"d": {"status": "new", "anchor": {"type": "new"}}}) == "骨架外"
    assert P.skeleton_state("d", {"d": {"status": "matched", "anchor": {"type": "ncit"}}}) == "骨架外"
    assert P.skeleton_state("drug:name:olaparib", IDENT) == "还没认准，不知在不在底图"
    [olap] = by(P.build_plan([BRAND], IDENT, BATCH), "product.ingredient")
    assert (olap["value"]["origin"], olap["value"]["skeleton"]) == ("rule", "还没认准，不知在不在底图")


def test_english_name_that_is_the_brand_is_never_an_ingredient():
    it = item("v", "u", "t", "2020-01-01", name_cn="奥拉帕利片", name_en="Lynparza Tablets", brand_en="LYNPARZA", ingredient="奥拉帕利",
              approval_no="H1", holder="甲", manufacturer="乙")
    [ing] = by(P.build_plan([it], IDENT, BATCH), "product.ingredient")
    assert ing["value"]["link"] == "missing" and "商品名" in ing["value"]["reason"]


def test_two_ingredients_on_one_drug_object_are_not_merged():
    it = item("v", "u", "t", "2020-01-01", name_cn="门冬氨酸钾镁注射液", name_en="Potassium Aspartate and Magnesium Aspartate Injection",
              ingredient="门冬氨酸钾；门冬氨酸镁", ingredients=["门冬氨酸钾", "门冬氨酸镁"], approval_no="国药准字H1", holder="甲", manufacturer="甲")
    ings = by(P.build_plan([it], {"drug:name:aspartate": SKEL("CHEMBL1")}, BATCH), "product.ingredient")
    assert len(ings) == 2 and all(c["value"]["link"] == "missing" for c in ings)


def test_odd_rows_skipped_or_cleaned():
    multi = item("v1", "u1", "t", "2020-01-01", name_cn="甲片", approval_no="H20180075;H20194001", ingredient="甲")
    blank = item("v2", "u2", "t", "2020-01-01", name_cn="乙片", approval_no=" 国药准字Ｈ20143390", ingredient="乙", brand_cn="/", brand_en="----",
                 manufacturer="四川汇宇制药股份有限公司（制剂生产）；上海辐新辐照技术有限公司（辐照灭菌）")
    plan = P.build_plan([multi, blank], {}, BATCH)
    assert plan["skipped"][0]["reason"].startswith("一条原件写了 2 个批准文号")
    assert [o["id_value"] for o in plan["objects"]] == ["国药准字H20143390"]  # 全角转半角、去空格
    assert not [c for c in by(plan, "product.alias") if c["value"]["kind"].startswith("商品名")]  # “/”“----”是没有商品名
    assert [(c["value"]["name"], c["value"]["note"]) for c in by(plan, "product.manufacturer")] == [
        ("四川汇宇制药股份有限公司", "制剂生产"), ("上海辐新辐照技术有限公司", "辐照灭菌")]


def test_counts_add_up(plan):
    n = plan["counts"]
    t = n["成分格（三分）"]
    assert n["对象表（上市产品）"] == 3
    assert (t["①按规矩真连上"], t["②规则给出候选（不算连上）"], t["③库里没有或其他原因"], t["合计"]) == (0, 4, 0, 4)
    assert n["合计要写的行"] == 3 + len(plan["claims"]) + 3


# ── 函数 ──────────────────────────────────────────────────────────────
@pytest.fixture
def src(plan):
    ctx = {"drugs": {o: {"name": o.split(":")[-1].title(), "status": v["status"], "audit": v["audit"], "method": v["method"],
                         "anchor_type": v["anchor"].get("type")} for o, v in IDENT.items()},
           "sources": {i["version_id"]: {"title": i["title"], "url": i["source_url"], "published_at": i["source_published_at"]["value"],
                                         "first_seen_at": i["first_seen_at"]} for i in (MAIN, COMBO, BRAND)},
           "brand_objects": {"product:approval_cn:H20180049": [{"object_id": "drug:name:lynparza tablets 150 mg", "name": "Lynparza® tablets 150 mg"}]}}
    return F.PreviewSource({**plan, "context": ctx})


def test_profile_five_outputs_and_roles_in_separate_rows(src):
    got = F.product_profile("product:approval_cn:国药准字H10910081", src=src)
    assert got["function"] == "产品.档案" and got["version"] == "5"
    # 分块报状态：产品已认准；成分有候选待人核；公司没认准——有缺口就不报整页“正常”
    assert got["status_blocks"] == {"产品": "产品已认准", "成分": "1 个有候选、待人核", "公司": "公司没认准"}
    assert got["status"]["text"] != "正常"
    assert got["total"]["缺关联的成分"] == 1
    assert got["statement"] == "按今天算；只含目录集这一条原件；公司还没认准。" and "公开药物库编号" in got["statement_detail"]
    holders = [r for r in got["rows"] if r["section"] == "上市许可持有人"]
    makers = [r for r in got["rows"] if r["section"] == "生产企业"]
    assert [r["text"] for r in holders] == ["山东新华制药股份有限公司"] and [r["text"] for r in makers] == ["新华制药（高密）有限公司"]
    assert holders[0]["valid"] == {"from": "未知", "to": "未知"} and holders[0]["company"] == "公司未认准"
    assert (makers[0]["address"], makers[0]["site"]) == ("原件没写", "分不开")  # 不建场地对象，厂区分不开照实标
    for r in got["rows"]:
        assert r["nature"] == "事实"
        assert r["source"]["url"] == MAIN["source_url"] and r["source"]["at"] and r["source"]["quote"]
    assert got["total"]["上市许可持有人"] == 1 and got["total"]["生产企业"] == 1 and got["total"]["已连上的成分（不重复的药对象）"] == 0
    assert got["total"]["清单行数"] == len(got["rows"])
    [ing] = [r for r in got["rows"] if r["section"] == "成分"]
    assert ing["text"] == "尼莫地平" and ing["candidates"][0]["found_by"] == "同条原件英文名去剂型/去盐后对上"
    # 来路五档：目录集各栏是“官方栏目原样”；规则找到的成分候选是“模型或规则判定（只是候选）”；候选药在底图里
    assert {r["origin"] for r in got["rows"] if r["section"] != "成分"} == {"官方栏目原样"}
    assert ing["origin"] == "模型或规则判定（只是候选）" and ing["candidates"][0]["origin"] == "模型或规则判定（只是候选）"
    assert ing["candidates"][0]["skeleton"] == "骨架内"
    assert all(x["origin"] == "官方栏目原样" for d in got["slots"] for x in d["slots"] if x["value"] != "未知")
    assert [d["direction"] for d in got["slots"]] == ["制剂", "质量", "临床药学", "药事管理"]  # 药理、生物药、中药不在产品页
    filled = {s["name"]: (s["value"], s["source"]["at"]) for d in got["slots"] for s in d["slots"] if s["value"] != "未知"}
    assert filled == {"剂型": ("片剂", "剂型"), "规格": ("30mg", "规格"), "是不是参比制剂": ("否", "参比制剂"), "一致性评价": ("已通过", "收录类别")}
    assert any(r["label"] == "目录集写的批准日期" and r["text"] == "2026-10-15" for r in got["rows"])


def test_profile_brand_counterexample_flags_missing_link_and_clue(src):
    got = F.product_profile("product:approval_cn:H20180049", src=src)
    assert got["status"]["text"] != "正常" and got["status_blocks"]["成分"] == "1 个有候选、待人核"
    assert {s["name"]: s["value"] for d in got["slots"] for s in d["slots"]}["一致性评价"] == "未知"  # 进口原研药品：原件没写
    [ing] = [r for r in got["rows"] if r["section"] == "成分"]
    assert ing["link"] == "缺关联" and ing["candidates"][0]["ref"] == "drug:name:olaparib"
    assert [c["nature"] for c in got["clues"]] == ["线索"] and got["clues"][0]["note"] == "可能相关，待核对"
    assert got["total"]["清单行数"] == len(got["rows"])  # 线索不进清单、不进合计


def test_ingredient_products_counts_and_partial_coverage(src):
    got = F.ingredient_products("drug:name:ampicillin", src=src)
    assert got["rows"] == [] and got["total"]["产品（批准文号）"] == 0  # 规则候选不算连上
    assert [c["approval_no"] for c in got["clues"]] == ["国药准字H20023473"] and got["clues"][0]["nature"] == "线索"
    assert got["status"]["text"] == "覆盖不全"  # 目录集没整批写入，也不报假零
    assert F.ingredient_products("drug:name:olaparib", src=src)["status"]["text"] == "对象没认准"


def test_history_dates_not_open(src):
    old = "2025-01-01"
    for fn, ref in ((F.product_profile, "product:approval_cn:国药准字H10910081"), (F.ingredient_products, "drug:name:nimodipine")):
        assert fn(ref, business_date=old, src=src)["refused"] == "这个历史口径还没开放"
        assert fn(ref, known_date=old, src=src)["refused"] == "这个历史口径还没开放"
        assert "refused" not in fn(ref, business_date=date.today().isoformat(), src=src)


def test_retracted_batch_is_not_read_and_restore_brings_back(plan):
    pid = "product:approval_cn:国药准字H10910081"
    claims = [{**c, "claim_id": i + 1} for i, c in enumerate(plan["claims"]) if c["subject_id"] == pid]
    gone = claims + [{"claim_id": 900, "subject_id": pid, "predicate": P.RETRACT, "value": {"batch": BATCH}}]
    assert F.live_claims(gone) == []
    back = gone + [{"claim_id": 901, "subject_id": pid, "predicate": P.RESTORE, "value": {"batch": BATCH}}]
    assert len(F.live_claims(back)) == len(claims)


def test_product_page_shows_no_codes_or_field_names(src):
    page = F.product_page("product:approval_cn:国药准字H10910081", src=src)
    shown = json.dumps({k: v for k, v in page.items() if k not in ("ref",)}, ensure_ascii=False)
    for bad in ("product.", "approval_cn", "holder", "manufacturer", "cde_hymlj"):
        assert bad not in shown.replace('"ref": "product:approval_cn:', '"ref": "')
    assert page["kind_label"] == "上市产品" and page["header"]["ids"] == [{"label": "批准文号", "value": "国药准字H10910081"}]
    # 出处和对象页同一套：每行带原件版本号（version_id、version_label），页面一行“版本未知”都没有
    rows = page["product"]["rows"]
    assert all(r["source"]["version_id"] == "v-main" and r["source"]["version_label"] == "v-main" for r in rows)
    assert page["provenance"] == {"rows": len(rows), "version_unknown": 0, "unknown_label": "版本未知"}


def test_search_finds_a_product_by_its_whole_approval_number():
    """找对象（d2a2154 的等值流程）：批准文号整串（全角、空格不计）等值对上上市产品；几个文号连写的不当一个。"""
    from core_engine import object_page as op

    for q in ("国药准字H10910081", "国药准字 Ｈ10910081", " 国药准字H10910081 "):
        assert "product:approval_cn:国药准字H10910081" in op._exact_keys(q)
    assert "product:approval_cn:H20180049" in op._exact_keys("H20180049")
    assert not [k for k in op._exact_keys("H20180075;H20194001") if k.startswith("product:")]
    assert op.EXACT_BY[("product", "approval_cn")].startswith("批准文号完全相同") and op.KIND_LABEL["product"] == "上市产品"



def test_same_name_company_object_is_only_a_candidate(plan):
    """原件写的持有人名字和已有公司对象整串相同：列成“同名公司对象（候选，待人核）”，不算连上、不改来路。"""
    ctx = {"sources": {}, "drugs": {}, "orgs_named": {"山东新华制药股份有限公司": [{"ref": "org:cn_name:山东新华制药股份有限公司", "name": "山东新华制药股份有限公司"}]}}
    got = F.product_profile("product:approval_cn:国药准字H10910081", src=F.PreviewSource({**plan, "context": ctx}))
    [holder] = [r for r in got["rows"] if r["section"] == "上市许可持有人"]
    [maker] = [r for r in got["rows"] if r["section"] == "生产企业"]
    assert holder["same_name_orgs"] == [{"ref": "org:cn_name:山东新华制药股份有限公司", "name": "山东新华制药股份有限公司", "note": "同名公司对象（候选，待人核）"}]
    assert holder["company"] == "公司未认准" and holder["origin"] == "官方栏目原样" and "ref" not in holder
    assert maker["same_name_orgs"] == []
    assert got["status_blocks"]["公司"] == "公司没认准（有同名候选）"
