"""core_engine/judgments.py（M60）：国别复核、确认同一个药、撤销、等人核清单、留痕。
跑在临时测试库 atlas_test_<随机>（同 test_objects_reset.py），真库一行不碰。"""
import json

import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

from core_engine import companies as co
from core_engine import judgments as J


def obj(conn, oid, kind, name=""):
    conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) VALUES (:o, :k, :sc, :v, :n)"),
                 {"o": oid, "k": kind, "sc": oid.split(":", 2)[1], "v": oid.split(":", 2)[2], "n": name})


def claim(conn, subject, predicate, value, method="registry"):
    conn.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES (:s, :p, CAST(:v AS jsonb), :m)"),
                 {"s": subject, "p": predicate, "v": json.dumps(value), "m": method})


def n_claims(eng):
    with eng.connect() as c:
        return c.execute(text("SELECT count(*) FROM atlas_claims")).scalar_one()


def effective(eng, subject, predicate):
    with eng.connect() as c:
        return c.execute(text("SELECT value, method FROM atlas_claims WHERE subject_id=:s AND predicate=:p ORDER BY claim_id DESC LIMIT 1"),
                         {"s": subject, "p": predicate}).first()


@pytest.fixture
def world(engine):  # noqa: F811
    """一家待复核的公司 Alpha（2 个试验）、一家不待复核的 Beta；药 A（2 个试验）、药 B（1 个试验）、药 C。"""
    org = "org:registry_name:alpha pharma"
    with engine.begin() as c:
        obj(c, org, "org", "Alpha Pharma")
        obj(c, "org:registry_name:beta", "org", "Beta")
        c.execute(text("INSERT INTO atlas_sponsors (name_norm, name, country, country_method, needs_review) VALUES "
                       "('alpha pharma', 'Alpha Pharma', 'CN', 'model', TRUE), ('beta', 'Beta', 'US', 'model', FALSE)"))
        claim(c, org, "org.country", {"country": "CN", "needs_review": True, "country_method": "model"}, "model")
        for n, o in ((1, org), (2, org), (3, "org:registry_name:beta")):
            obj(c, f"trial:nct:NCT{n}", "trial")
            claim(c, f"trial:nct:NCT{n}", "trial.sponsor", {"object_id": o, "name": "x"})
        for d in "ABC":
            obj(c, f"drug:dev_code:{d}", "drug", f"Drug{d}")
        for n, ds in ((1, "A"), (2, "A"), (3, "B")):
            claim(c, f"trial:nct:NCT{n}", "trial.test_drugs", {"drugs": [{"object_id": f"drug:dev_code:{d}", "name": d} for d in ds], "arm_unknown": False})
        claim(c, "drug:dev_code:A", "drug.possibly_same", {"object_id": "drug:dev_code:B", "status": "待人核", "evidence": "写法差一个数字"})
        claim(c, "drug:dev_code:C", "drug.name_check", {"verdict": "unsure", "reason": "拿不准"}, "model")
    return engine, org


def test_country_confirm_appends_and_overrides_then_revoke_restores(world):
    eng, org = world
    before = n_claims(eng)
    out = J.apply("country", engine=eng, org_id=org, country="cn", province="江苏", city="苏州", note="官网注册地在苏州", by="张三")
    assert out["ok"] and out["after"]["china"] and out["affected"]["trials_n"] == 2 and out["affected"]["trials"] == ["NCT1", "NCT2"]
    assert n_claims(eng) == before + 2  # 留痕 + 效力，旧的不动
    v, m = effective(eng, org, "org.country")
    assert m == "reviewed" and v["country"] == "CN" and v["by"] == "张三" and v["city"] == "苏州" and "needs_review" not in v
    with eng.connect() as c:
        sp = c.execute(text("SELECT reviewed_country, needs_review FROM atlas_sponsors WHERE name_norm='alpha pharma'")).first()
        assert tuple(sp) == ("CN", False)
        assert c.execute(text("SELECT count(*) FROM atlas_claims WHERE claim_id <= 0")).scalar_one() == 0
    mid = n_claims(eng)
    rv = J.do_revoke(engine=eng, judgment_id=out["judgment_id"], note="点错了", by="李四")
    assert rv["ok"] and n_claims(eng) == mid + 2  # 撤销也是追加：撤销说法 + 还原值
    v, m = effective(eng, org, "org.country")
    assert m == "model" and v["needs_review"] is True and v["country"] == "CN"
    with eng.connect() as c:
        sp = c.execute(text("SELECT reviewed_country, reviewed_at, needs_review FROM atlas_sponsors WHERE name_norm='alpha pharma'")).first()
        assert tuple(sp) == (None, None, True)
    assert n_claims(eng) >= before  # 只多不少
    with pytest.raises(J.JudgmentError) as e:
        J.do_revoke(engine=eng, judgment_id=out["judgment_id"], note="再撤", by="李四")
    assert e.value.code == "already_revoked"
    tr = J.trail(engine=eng)["rows"]
    assert [r["action"] for r in tr] == ["revoke", "confirm"] and tr[1]["revoked_by"] == rv["judgment_id"] and tr[1]["object"]["name"] == "Alpha Pharma"


def test_second_judgment_covers_first_and_only_latest_can_be_revoked(world):
    eng, org = world
    first = J.apply("country", engine=eng, org_id=org, country="CN", note="一", by="甲")
    second = J.apply("country", engine=eng, org_id=org, country="US", note="二", by="乙")
    assert second["before"]["country"] == "CN" and not second["after"]["china"]
    with pytest.raises(J.JudgmentError) as e:
        J.do_revoke(engine=eng, judgment_id=first["judgment_id"], note="x", by="乙")
    assert e.value.code == "not_latest"
    J.do_revoke(engine=eng, judgment_id=second["judgment_id"], note="x", by="乙")
    assert effective(eng, org, "org.country")[0]["country"] == "CN"  # 回到第一次人复核的样子
    assert effective(eng, org, "org.country")[0]["by"] == "甲"


def test_note_and_by_required_and_bad_input_refused_without_writing(world):
    eng, org = world
    before = n_claims(eng)
    for kw in ({"note": "  ", "by": "甲", "country": "CN"}, {"note": "x", "by": "", "country": "CN"}, {"note": "x", "by": "甲", "country": "China"}):
        with pytest.raises(J.JudgmentError):
            J.apply("country", engine=eng, org_id=org, **kw)
    with pytest.raises(J.JudgmentError) as e:
        J.apply("country", engine=eng, org_id="org:registry_name:nobody", country="CN", note="x", by="甲")
    assert e.value.code == "no_such_object"
    with pytest.raises(J.JudgmentError) as e:
        J.apply("country", engine=eng, org_id=org, country="CN", note="x", by="甲", expect_claim_id=999999)
    assert e.value.code == "changed"
    assert n_claims(eng) == before


def test_same_drug_merges_into_the_one_with_more_trials_changes_count_and_revoke_restores(world):
    eng, _ = world
    A, B = "drug:dev_code:A", "drug:dev_code:B"
    out = J.apply("same_drug", engine=eng, drug_a=B, drug_b=A, verdict="same", note="写法差一个数字", by="专家")
    assert out["merged"] == {"from": B, "into": A}  # A 有 2 个试验，B 有 1 个：默认留 A
    assert out["drug_count_after"] == out["drug_count_before"] - 1
    v, m = effective(eng, B, "drug.identity")
    assert m == "reviewed" and v["status"] == "matched" and v["anchor"] == {"type": "object", "object_id": A}
    assert effective(eng, A, "drug.possibly_same")[0]["status"] == J.CONFIRMED_SAME
    assert J.pending(engine=eng)["counts"]["same_drug"] == 0
    rv = J.do_revoke(engine=eng, judgment_id=out["judgment_id"], note="撤", by="专家")
    assert rv["drug_count_after"] == out["drug_count_before"]
    assert effective(eng, B, "drug.identity")[0]["status"] == "human"
    assert effective(eng, A, "drug.possibly_same")[0]["status"] == "待人核" and J.pending(engine=eng)["counts"]["same_drug"] == 1


def test_same_drug_keep_can_be_swapped_and_cycle_refused(world):
    eng, _ = world
    A, B = "drug:dev_code:A", "drug:dev_code:B"
    out = J.apply("same_drug", engine=eng, drug_a=A, drug_b=B, verdict="same", keep=B, note="按名单写法留 B", by="专家")
    assert out["merged"] == {"from": A, "into": B}
    with pytest.raises(J.JudgmentError) as e:
        J.apply("same_drug", engine=eng, drug_a=A, drug_b=B, verdict="same", keep=A, note="反过来", by="专家")
    assert e.value.code in ("cycle", "already")


def test_different_drops_the_pair_from_pending_and_never_changes_count(world):
    eng, _ = world
    out = J.apply("same_drug", engine=eng, drug_a="drug:dev_code:A", drug_b="drug:dev_code:B", verdict="different", note="不是", by="专家")
    assert out["merged"] is None and out["drug_count_after"] == out["drug_count_before"]
    assert J.pending(engine=eng)["counts"]["same_drug"] == 0
    assert effective(eng, "drug:dev_code:B", "drug.possibly_same")[0]["status"] == J.CONFIRMED_DIFFERENT


def test_pending_counts_equal_the_three_kinds_and_rows_sorted_by_trials(world):
    eng, org = world
    p = J.pending(engine=eng)
    assert p["counts"] == {"country": 1, "same_drug": 1, "not_drug_name": 1, "same_company": 0, "drug_link": 0, "total": 3}
    assert [r["kind"] for r in p["rows"]][0] in ("country", "same_drug")  # 各 2、3 个试验里有试验的在前，没试验的"不是药名"在后
    assert p["rows"][-1]["kind"] == "not_drug_name" and p["rows"][-1]["trials"] == 0
    country = [r for r in p["rows"] if r["kind"] == "country"][0]
    assert country["trials"] == 2 and country["ncts"] == ["NCT1", "NCT2"]
    pair = [r for r in p["rows"] if r["kind"] == "same_drug"][0]
    assert pair["trials"] == 3 and {pair["object"]["id"], pair["other"]["id"]} == {"drug:dev_code:A", "drug:dev_code:B"}
    J.apply("country", engine=eng, org_id=org, country="CN", note="x", by="甲")
    assert J.pending(engine=eng)["counts"]["country"] == 0
    assert [r["kind"] for r in J.pending(kind="not_drug_name", engine=eng)["rows"]] == ["not_drug_name"]


def test_object_state_shows_active_judgment_until_revoked(world):
    eng, org = world
    j = J.apply("country", engine=eng, org_id=org, country="CN", note="x", by="甲")
    assert [x["judgment_id"] for x in J.object_state(org, eng)["active"]] == [j["judgment_id"]]
    J.do_revoke(engine=eng, judgment_id=j["judgment_id"], note="x", by="甲")
    assert J.object_state(org, eng)["active"] == []


def test_claims_table_still_refuses_updates(world):
    eng, _ = world
    with pytest.raises(Exception):
        with eng.begin() as c:
            c.execute(text("UPDATE atlas_claims SET quote='x'"))


# ── 两家公司（M66）────────────────────────────────────────────────────
CN, EN, GRP = "org:cn_name:苏州宜联生物医药有限公司", "org:registry_name:medilink therapeutics suzhou", "org:cn_name:宜联集团"


@pytest.fixture
def companies(world):
    eng, org = world
    with eng.begin() as c:
        obj(c, CN, "org", "苏州宜联生物医药有限公司")
        obj(c, EN, "org", "MediLink Therapeutics (Suzhou)")
        obj(c, GRP, "org", "宜联集团")
        obj(c, "org:cn_name:甲", "org", "甲")
        obj(c, "org:cn_name:乙", "org", "乙")
        claim(c, "trial:nct:NCT1", "trial.sponsor", {"object_id": EN, "name": "x"})  # 英文那边有一个试验（下面两条 app.company_ref 借试验对象当受理号用，只看谓词）
        claim(c, "trial:nct:NCT2", "app.company_ref", {"orgs": [CN]})
        claim(c, "trial:nct:NCT3", "app.company_ref", {"orgs": [CN, GRP]})
        cand = {"object_id": EN, "status": "待人核", "source": "same_drug_bridge", "source_label": "同药桥", "score": 0.9, "evidence": "同一个药 YL201", "relation": "same"}
        claim(c, CN, "org.same_as_candidate", cand)
        claim(c, CN, "org.member_of_candidate", {"object_id": GRP, "status": "待人核", "source": "name_contains", "source_label": "名字含集团名", "evidence": "x", "relation": "member_of"})
        claim(c, "org:cn_name:甲", "org.same_as_candidate", {"object_id": "org:cn_name:乙", "status": "待人核", "source": "model_proposal", "source_label": "模型", "evidence": "y", "relation": "same"})
    return eng


def test_company_candidates_are_listed_with_source_and_impact(companies):
    eng = companies
    p = J.pending(kind="same_company", engine=eng)
    rows = {(r["object"]["id"], r["source"]): r for r in p["rows"]}
    assert p["counts"]["same_company"] == 3 and len(p["rows"]) == 3
    bridge = rows[(CN, "same_drug_bridge")]
    assert bridge["source"] == "same_drug_bridge" and bridge["relation"] == "same" and {bridge["other"]["id"]} == {EN}
    assert bridge["applications"] == 2 and bridge["trials"] == 1  # CXSL1、CXSL2 两个受理号；英文那边的试验 NCT1
    assert J.pending(engine=eng)["counts"]["total"] == 3 + 3 and J.pending(kind="country", engine=eng)["counts"]["same_company"] == 3


def test_same_company_merges_keeping_the_chinese_object_and_revoke_restores_the_candidate(companies):
    eng = companies
    before = n_claims(eng)
    out = J.apply("same_company", engine=eng, org_a=EN, org_b=CN, verdict="same", note="同药桥 YL201 核过了", by="专家")
    assert out["merged"] == {"from": EN, "into": CN}  # 默认留中文
    v, m = effective(eng, EN, "org.same_as")
    assert m == "reviewed" and v["anchor"]["object_id"] == CN and v["evidence_ref"]["by"] == "专家"
    assert effective(eng, CN, "org.same_as_candidate")[0]["status"] == co.CONFIRMED_SAME
    assert J.pending(kind="same_company", engine=eng)["counts"]["same_company"] == 2
    assert n_claims(eng) > before
    rv = J.do_revoke(engine=eng, judgment_id=out["judgment_id"], note="点错", by="专家")
    assert effective(eng, EN, "org.same_as")[0]["status"] == "revoked"
    assert effective(eng, CN, "org.same_as_candidate")[0]["status"] == "待人核" and J.pending(kind="same_company", engine=eng)["counts"]["same_company"] == 3
    assert rv["ok"] and J.trail(kind="same_company", engine=eng)["rows"][0]["action"] == "revoke"


def test_different_company_leaves_the_list_and_subsidiary_writes_member_of_but_never_merges(companies):
    eng = companies
    J.apply("same_company", engine=eng, org_a="org:cn_name:甲", org_b="org:cn_name:乙", verdict="different", note="不是", by="专家")
    assert J.pending(kind="same_company", engine=eng)["counts"]["same_company"] == 2
    out = J.apply("same_company", engine=eng, org_a=CN, org_b=GRP, verdict="subsidiary", parent=GRP, note="年报写明是子公司", by="专家")
    assert out["member_of"] == {"child": CN, "parent": GRP}
    assert effective(eng, CN, "org.member_of")[0]["group"] == {"object_id": GRP}
    with pytest.raises((J.JudgmentError, co.CompanyError)) as e:  # 母子不能再并成一家
        J.apply("same_company", engine=eng, org_a=CN, org_b=GRP, verdict="same", note="x", by="专家")
    assert e.value.code == "parent_child"
    with pytest.raises((J.JudgmentError, co.CompanyError)) as e:
        J.apply("same_company", engine=eng, org_a=CN, org_b=GRP, verdict="subsidiary", note="x", by="专家")
    assert e.value.code == "bad_parent"


def test_same_company_merge_then_subsidiary_refused(companies):
    eng = companies
    J.apply("same_company", engine=eng, org_a=EN, org_b=CN, verdict="same", note="x", by="专家")
    with pytest.raises((J.JudgmentError, co.CompanyError)) as e:
        J.apply("same_company", engine=eng, org_a=EN, org_b=CN, verdict="subsidiary", parent=CN, note="x", by="专家")
    assert e.value.code == "same_group"


def test_merging_a_member_moves_its_main_object_so_the_chain_is_not_cut(companies):
    eng = companies
    J.apply("same_company", engine=eng, org_a=EN, org_b=CN, verdict="same", note="x", by="专家")  # EN -> CN
    out = J.apply("same_company", engine=eng, org_a=EN, org_b=GRP, verdict="same", keep=GRP, note="并到集团", by="专家")
    assert out["merged"] == {"from": CN, "into": GRP}  # 挪的是 EN 的主对象 CN
    assert effective(eng, EN, "org.same_as")[0]["anchor"]["object_id"] == CN  # EN 还指着 CN，没被改写
    assert effective(eng, CN, "org.same_as")[0]["anchor"]["object_id"] == GRP
    assert co._final(eng.connect(), EN) == GRP
    with pytest.raises((J.JudgmentError, co.CompanyError)) as e:  # 已在同一个主对象下，再并就拒
        J.apply("same_company", engine=eng, org_a=EN, org_b=GRP, verdict="same", keep=GRP, note="again", by="专家")
    assert e.value.code == "already"


def test_drugs_the_flow_sent_to_a_person_are_in_the_pending_list_and_a_person_can_link_and_revoke(world):
    """M52 认药转人工的、检查驳回的、骨架几个节点候选的，都进 drug_link 清单；人定认到哪里，撤销回到清单。"""
    eng, _ = world
    with eng.begin() as c:
        claim(c, "drug:dev_code:C", "drug.identity", {"anchor": {"type": "human"}, "status": "human", "step": "alias_exact", "reason": "底图上几个节点可能是同一个药",
                                                      "candidates": [], "checks": {}, "merge_candidate": {"rule": "hydrate_or_salt"}})
        claim(c, "drug:dev_code:B", "drug.identity", {"anchor": {"type": "new"}, "status": "rejected_by_check", "step": "check", "reason": "病种大类不符",
                                                      "candidates": [], "checks": {}})
    p = J.pending(kind="drug_link", engine=eng)
    assert p["counts"]["drug_link"] == 2 and {r["object"]["id"] for r in p["rows"]} == {"drug:dev_code:B", "drug:dev_code:C"}
    out = J.apply("link_drug", engine=eng, drug="drug:dev_code:C", anchor="skeleton:CHEMBL1", note="名字和靶点对得上", by="张三")
    assert out["ok"] and J.pending(kind="drug_link", engine=eng)["counts"]["drug_link"] == 1
    v, m = effective(eng, "drug:dev_code:C", "drug.identity")
    assert m == "reviewed" and v["status"] == "matched" and v["by"] == "张三" and v["judgment_id"] == out["judgment_id"]
    with pytest.raises(J.JudgmentError) as e:
        J.apply("link_drug", engine=eng, drug="drug:dev_code:C", anchor="new", note="再改", by="李四")
    assert e.value.code == "already"
    J.do_revoke(engine=eng, judgment_id=out["judgment_id"], note="点错了", by="李四")
    assert J.pending(kind="drug_link", engine=eng)["counts"]["drug_link"] == 2  # 回到清单
    with pytest.raises(J.JudgmentError) as e:
        J.apply("link_drug", engine=eng, drug="drug:dev_code:C", anchor="bogus", note="x", by="张三")
    assert e.value.code == "bad_anchor"


def test_web_search_and_model_sponsors_are_pending_with_reason_and_a_person_click_makes_them_human(world):
    eng, org = world
    with eng.begin() as c:  # 11-30 那批：国别口径照旧取 reviewed_country，但不是人核的
        c.execute(text("INSERT INTO atlas_sponsors (name_norm, name, country, country_method, needs_review, reviewed_country, reviewed_evidence, reviewed_at, review_kind) VALUES "
                       "('w', 'W', 'US', 'model', FALSE, 'CN', 'https://w.example/p', NOW(), 'web_search'), "
                       "('m', 'M', 'US', 'model', FALSE, 'CN', '凭已知', NOW(), 'model')"))
    rows = {r["object"]["id"]: r for r in J.pending(kind="country", engine=eng)["rows"]}
    assert "网上查的、待人核" in rows["org:registry_name:w"]["reason"] and "https://w.example/p" in rows["org:registry_name:w"]["reason"]
    assert "模型判定、待人核" in rows["org:registry_name:m"]["reason"]
    assert J.pending(engine=eng)["counts"]["country"] == 3
    with eng.begin() as c:
        obj(c, "org:registry_name:w", "org", "W")
    out = J.apply("country", engine=eng, org_id="org:registry_name:w", country="US", note="核过了", by="甲")
    kind = lambda: eng.connect().execute(text("SELECT review_kind FROM atlas_sponsors WHERE name_norm='w'")).scalar_one()  # noqa: E731
    assert kind() == "human" and J.pending(engine=eng)["counts"]["country"] == 2
    J.do_revoke(engine=eng, judgment_id=out["judgment_id"], note="点错", by="乙")
    assert kind() == "web_search" and J.pending(engine=eng)["counts"]["country"] == 3


def test_drug_link_list_dedupes_by_spelling_orders_by_use_lists_dose_free_candidate_and_follow_count_and_a_confirm_follows_the_spelling(world):
    eng, _ = world
    with eng.begin() as c:
        for oid, name in (("drug:name:g1", "gabapentin 1200mg/day"), ("drug:name:g2", "Gabapentin 1200 mg/day"), ("drug:name:z1", "Zzz Drug"), ("drug:name:z2", "zzz-drug")):
            obj(c, oid, "drug", name)
        claim(c, "drug:name:g1", "drug.identity", {"anchor": {"type": "human"}, "status": "human", "step": "gate", "reason": "复方或多个药写在一起", "candidates": [],
                                                   "checks": {}, "gate": {"side": "own", "reason": "复方或多个药写在一起"}})
        claim(c, "drug:name:g2", "drug.identity", {"anchor": {"type": "new"}, "status": "new", "step": "none", "reason": "r", "candidates": [], "checks": {}})
        for z in ("z1", "z2"):
            claim(c, f"drug:name:{z}", "drug.identity", {"anchor": {"type": "human"}, "status": "human", "step": "alias_exact", "reason": "转人工", "candidates": [], "checks": {}})
    p = J.pending(kind="drug_link", engine=eng)
    rows = p["rows"]
    assert p["counts"]["drug_link"] == 2 and p["drug_link_objects"] == 3  # 3 个对象，2 个写法
    first = rows[0]
    assert first["tier"] == 0 and first["over_revoked"] and first["candidate_name"] == "gabapentin" and first["tier_label"] == "撤过头的带剂量真药"
    z = [r for r in rows if r["spelling"] == "zzzdrug"][0]
    assert z["objects_n"] == 2 and z["follow_n"] == 1 and "跟着连" in z["follow_text"] and z["tier"] == 4
    out = J.apply("link_drug", engine=eng, drug="drug:name:z1", anchor="new", note="写法确认是新药", by="张三")
    assert out["followed"] == 1
    assert effective(eng, "drug:name:z2", "drug.identity")[0]["step"] == "review_follow"
    assert J.pending(kind="drug_link", engine=eng)["counts"]["drug_link"] == 1
    J.do_revoke(engine=eng, judgment_id=out["judgment_id"], note="点错了", by="李四")
    assert J.pending(kind="drug_link", engine=eng)["counts"]["drug_link"] == 2  # 同写法的一起回到清单
