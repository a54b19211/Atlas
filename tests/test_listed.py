"""M46：名单文件校验、表转换、对普查盘机构的整名匹配、只读接口。不连库（读普查盘那一步换成替身）、不出网。"""
import copy
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers import objects as objects_router
from core_engine import listed, listed_table


def row(**given):
    base = {"name_cn": "江苏恒瑞医药股份有限公司", "name_en": "Jiangsu Hengrui Pharmaceuticals Co.,Ltd.",
            "aliases": ["恒瑞医药", "Jiangsu HengRui Medicine Co., Ltd."], "exchange": "SSE", "code": "600276",
            "category": "药企", "cik": None, "hkex_stock_id": None, "cninfo_org_id": None, "subsidiaries": [],
            "source": "product_table"}
    return {**base, **given}


def doc(*rows, **extra):
    return {"version": "l1.20261202.1", "orgs": list(rows), **extra}


def bad(data, word):
    with pytest.raises(listed.ListedInvalid) as caught:
        listed.validate(data)
    assert word in str(caught.value)


def test_a_good_file_passes_and_a_bad_row_says_which_row_and_why():
    listed.validate(doc(row(), row(name_cn="江苏恒瑞医药股份有限公司", exchange="HKEX", code="01276", category="药企")))
    bad(doc(row(), row(name_cn="乙")), "重复")  # 同一个 (exchange, code)
    bad(doc(row(), row(code="1276", exchange="HKEX")), "位数")  # 港股要五位
    bad(doc(row(category="糖果")), "category")
    bad(doc(row(exchange="TSE")), "exchange")
    bad(doc(row(name_cn="")), "name_cn")
    bad(doc(row(), row(code="688506")), "同一个 name_cn")
    bad({"orgs": []}, "version")
    bad(doc(row(active="no")), "active")
    broken = row()
    del broken["hkex_stock_id"]
    bad(doc(broken), "hkex_stock_id")
    bad(doc(row(), builtin_categories={"HKEX": {"6618": "器械"}}), "写法")
    listed.validate(doc(row(), builtin_categories={"HKEX": {"06618": "健康服务", "86618": "重复柜台"}, "US": {"PFE": "药企"}}))


def test_m32_columns_and_inactive_rows_are_passed_through_without_checking():
    listed.validate(doc(row(place_raw={"province": "江苏省"}, dual_hq=True, own_place="x", active=False)))


def test_match_is_whole_name_only_and_conflicting_names_are_reported_not_guessed():
    rows = [row(), row(name_cn="恒瑞港股", exchange="HKEX", code="01276", aliases=[], name_en="X Co", subsidiaries=[
        {"name_cn": "盛迪", "name_en": "Shengdi Pharma"}])]
    ids = {"org:registry_name:jiangsu hengrui medicine", "org:registry_name:shengdi", "org:registry_name:other"}
    sponsors = {"jiangsu hengrui medicine": "Jiangsu HengRui Medicine Co., Ltd.",
                "jiangsu hengrui pharmaceutical": "Jiangsu Hengrui Pharmaceutical Co., Ltd."}
    found, conflicts = listed.match(rows, ids, sponsors)
    assert found[0]["org_object_ids"] == ["org:registry_name:jiangsu hengrui medicine"]
    assert found[0]["matched_names"] == ["Jiangsu HengRui Medicine Co., Ltd."]  # 第二个写法没写进 aliases：不模糊，不认
    assert found[1] == {"org_object_ids": [], "matched_names": []} and conflicts == []
    clash = [row(), row(name_cn="别家", exchange="HKEX", code="00001", aliases=["Jiangsu HengRui Medicine"], name_en="")]
    found, conflicts = listed.match(clash, ids, sponsors)
    assert conflicts == [{"name_norm": "jiangsu hengrui medicine", "name_cn": ["别家", "江苏恒瑞医药股份有限公司"]}]
    assert found[0]["org_object_ids"] == [] and found[0]["matched_names"] == []  # 争的那个名两边都不认


def test_the_endpoint_returns_the_file_rows_plus_computed_matches_and_never_writes(tmp_path, monkeypatch):
    path = tmp_path / "listed.json"
    path.write_text(json.dumps(doc(row(), row(name_cn="没试验的公司", code="002422", exchange="SZSE", name_en="Nobody Bio",
                                              aliases=[]),
                                   builtin_categories={"HKEX": {"00241": "健康服务"}}), ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(listed, "LISTED_FILE", path)
    monkeypatch.setattr(listed, "read_census", lambda engine: ({"org:registry_name:jiangsu hengrui pharmaceuticals"},
                                                                {"jiangsu hengrui medicine": "Jiangsu HengRui Medicine Co., Ltd."}))
    app = FastAPI()
    app.include_router(objects_router.router)
    out = TestClient(app).get("/api/objects/listed-pharma", params={}).json() if False else None
    monkeypatch.setattr("db.session.get_engine", lambda: object())
    out = TestClient(app).get("/api/objects/listed-pharma").json()
    assert out["version"] == "l1.20261202.1" and "药企" in out["categories"] and "重复柜台" in out["categories"]
    first, second = out["orgs"]
    assert first["org_object_ids"] == ["org:registry_name:jiangsu hengrui pharmaceuticals"]
    assert first["matched_names"] == ["Jiangsu HengRui Medicine Co., Ltd."] and first["group"] == first["name_cn"]
    assert second["org_object_ids"] == [] and out["summary"] == {"rows": 2, "matched_rows": 1, "unmatched_rows": 1}
    assert out["builtin_categories"] == {"HKEX": {"00241": "健康服务"}}
    path.write_text("{}", encoding="utf-8")
    assert TestClient(app).get("/api/objects/listed-pharma").status_code == 500


TABLE = ["row", "batch", "exchange", "识别名", "code", "name_cn", "name_en", "aliases", "cik", "hkex_stock_id",
         "cninfo_org_id", "subsidiaries", "sponsor_names", "place_province", "出处", "category"]


def table_row(**given):
    base = dict.fromkeys(TABLE, "")
    base.update(given)
    return base


def test_table_conversion_follows_the_table_conventions():
    rows = [table_row(row="1", batch="A1", exchange="SSE", 识别名="恒瑞医药", code="600276", name_cn="江苏恒瑞医药股份有限公司",
                      name_en="Hengrui", aliases="恒瑞", cik="-", hkex_stock_id="-", cninfo_org_id="gssh0600276",
                      subsidiaries="盛迪|Suncadia；北京盛迪|", sponsor_names="Jiangsu HengRui Medicine Co., Ltd.[370]；Reistone[14]",
                      place_province="江苏省", 出处="年报"),
            table_row(row="2", batch="H3", exchange="HKEX", 识别名="信达生物（H 股）", code="1801", hkex_stock_id="（程序补）"),
            table_row(row="3", batch="U1", exchange="", 识别名="传奇生物"),
            table_row(row="4", exchange="HKEX", 识别名="某", code="02228", category="器械", hkex_stock_id="1234"),
            table_row(row="5", exchange="NASDAQ", 识别名="再鼎", code="zlab", cik="1668"),
            table_row(row="6", exchange="TSE", 识别名="某", code="1")]
    orgs, skipped = listed_table.convert(rows)
    first, hk, bare, us = orgs
    assert first["aliases"] == ["恒瑞", "恒瑞医药", "Jiangsu HengRui Medicine Co., Ltd.", "Reistone"]
    assert first["cik"] is None and first["hkex_stock_id"] is None and first["cninfo_org_id"] == "gssh0600276"
    assert first["subsidiaries"] == [{"name_cn": "盛迪", "name_en": "Suncadia"}, {"name_cn": "北京盛迪", "name_en": ""}]
    assert first["place_raw"] == {"province": "江苏省", "city": "", "kind": "", "doc": ""} and first["category"] == "药企"
    assert hk["code"] == "01801" and hk["name_cn"] == "信达生物" and "待核" in hk["source_note"] and hk["hkex_stock_id"] is None
    assert bare["category"] == "器械" and bare["hkex_stock_id"] == 1234
    assert us["code"] == "ZLAB" and us["cik"] == "1668"
    assert [why for _, why in skipped] == ["没有代码", "交易所认不出（TSE）"]
    listed.validate(doc(*orgs))


def test_main_writes_a_valid_file_and_keeps_the_hand_written_builtin_categories(tmp_path):
    table = tmp_path / "t.tsv"
    table.write_text("\t".join(TABLE) + "\n" + "\t".join(table_row(row="1", exchange="SSE", code="600276", name_cn="恒瑞")[k]
                                                           for k in TABLE) + "\n", encoding="utf-8")
    out = tmp_path / "listed_pharma.json"
    out.write_text(json.dumps({"builtin_categories": {"HKEX": {"00241": "健康服务"}}}), encoding="utf-8")
    assert listed_table.main([str(table), "--out", str(out), "--version", "l1.20261202.9"]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["version"] == "l1.20261202.9" and data["builtin_categories"] == {"HKEX": {"00241": "健康服务"}}
    assert [o["code"] for o in data["orgs"]] == ["600276"]


def test_the_checked_in_file_is_valid_and_covers_the_required_codes():
    data = listed.load()
    codes = {o["code"] for o in data["orgs"]}
    assert {"600276", "688506", "688336", "000661", "002422"} <= codes
    hk = data["builtin_categories"]["HKEX"]
    assert len(hk) == 183 and hk["86618"] == "重复柜台" and hk["06618"] == "健康服务"
    assert len(data["builtin_categories"]["US"]) == 35 and set(hk.values()) <= set(listed.CATEGORIES)
    assert copy.deepcopy(data) == data


def test_categories_nobody_has_checked_carry_the_note_and_checked_ones_do_not():
    rows = [table_row(row="1", exchange="SSE", code="600276", name_cn="恒瑞"),
            table_row(row="2", exchange="HKEX", code="02228", name_cn="晶泰", category="器械")]
    first, second = listed_table.convert(rows)[0]
    assert first["category_note"] == listed.CATEGORY_NOTE == "按名称初分，未核" and "category_note" not in second


def test_two_rows_with_the_same_code_are_reported_as_a_conflict_and_nothing_is_written_unless_asked(tmp_path, capsys):
    head = "\t".join(TABLE) + "\n"
    one = lambda **g: "\t".join(table_row(**g)[k] for k in TABLE) + "\n"  # noqa: E731
    table = tmp_path / "t.tsv"
    table.write_text(head + one(row="1", batch="H1", exchange="HKEX", code="06160", name_cn="百济神州", 识别名="百济")
                     + one(row="2", batch="V2", exchange="HKEX", code="6160", name_cn="BEONE", 识别名="BEONE"), encoding="utf-8")
    out = tmp_path / "listed.json"
    assert listed_table.main([str(table), "--out", str(out)]) == 3 and not out.exists()
    assert "冲突：HKEX 06160 有 2 行" in capsys.readouterr().err
    assert listed_table.main([str(table), "--out", str(out), "--keep-first"]) == 0
    assert [o["name_cn"] for o in json.loads(out.read_text(encoding="utf-8"))["orgs"]] == ["百济神州"]


def test_the_review_table_sets_the_checked_category_and_drops_the_note(tmp_path):
    head = "\t".join(TABLE) + "\n"
    table = tmp_path / "t.tsv"
    table.write_text(head + "\t".join(table_row(row="1", exchange="HKEX", code="08143", name_cn="金威")[k] for k in TABLE) + "\n",
                     encoding="utf-8")
    review = tmp_path / "review.tsv"
    review.write_text("代码\t类别\t备注\n8143\t医疗服务\t披露易主营\n02367\t其他\t\n", encoding="utf-8")
    out = tmp_path / "listed.json"
    out.write_text(json.dumps({"builtin_categories": {"HKEX": {"08143": "其他", "02367": "其他", "00013": "药企"}, "US": {}}}),
                   encoding="utf-8")
    assert listed_table.main([str(table), "--out", str(out), "--review", str(review)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["builtin_categories"]["HKEX"]["08143"] == "医疗服务"
    assert data["builtin_category_unreviewed"]["HKEX"] == ["00013"]          # 复核过的两家去掉了，没复核的还在
    assert data["orgs"][0]["category"] == "医疗服务" and "category_note" not in data["orgs"][0]
    bad = tmp_path / "bad.tsv"
    bad.write_text("code\tcategory\n08143\t糖果\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        listed_table.read_review(str(bad))


def test_news_page_is_optional_and_checked():
    good = {"url": "https://x.com/news", "mode": "static", "body": "store"}
    listed.validate(doc(row(news_page=good)))
    listed.validate(doc(row(news_page={**good, "mode": "browser", "detail_mode": "static", "body": "title_only", "note": "条款"})))
    listed.validate(doc(row(news_page={**good, "skip": "robots 禁止"})))
    bad(doc(row(news_page="x")), "news_page")
    bad(doc(row(news_page={**good, "url": "ftp://x"})), "url")
    bad(doc(row(news_page={**good, "mode": "js"})), "mode")
    bad(doc(row(news_page={**good, "detail_mode": "rss"})), "detail_mode")
    bad(doc(row(news_page={**good, "body": "all"})), "body")
    bad(doc(row(news_page={**good, "skip": ""})), "skip")
    bad(doc(row(news_page={**good, "extra": 1})), "不认识的键")
    bad(doc(row(news_page=good), row(exchange="HKEX", code="01276", news_page=good)), "只写一行")


def test_the_real_file_has_a_news_page_for_the_trial_companies():
    data = listed.load()
    pages = {r["name_cn"]: r["news_page"] for r in data["orgs"] if r.get("news_page")}
    assert len(pages) == 10
    assert pages["上海复星医药（集团）股份有限公司"]["body"] == "store" and pages["再鼎医药"]["body"] == "store"  # 12-02 主人告知已取得官方许可
    assert pages["康方生物"]["skip"] and pages["信达生物"]["mode"] == "rss"


def test_a_hand_added_news_page_survives_a_reconversion(tmp_path):
    head = "\t".join(TABLE) + "\n"
    table = tmp_path / "t.tsv"
    table.write_text(head + "\t".join(table_row(row="1", exchange="SSE", code="600276", name_cn="恒瑞")[k] for k in TABLE) + "\n",
                     encoding="utf-8")
    page = {"url": "https://x.com/news", "mode": "static", "body": "store"}
    out = tmp_path / "listed.json"
    out.write_text(json.dumps({"orgs": [{"exchange": "SSE", "code": "600276", "news_page": page}], "builtin_categories": {}}), encoding="utf-8")
    assert listed_table.main([str(table), "--out", str(out), "--version", "l1.20261202.9"]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["orgs"][0]["news_page"] == page
