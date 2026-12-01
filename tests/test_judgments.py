"""core_engine/judgments.py（M60）：国别复核、确认同一个药、撤销、等人核清单、留痕。
跑在临时测试库 atlas_test_<随机>（同 test_objects_reset.py），真库一行不碰。"""
import json

import pytest
from sqlalchemy import text
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)

from core_engine import judgments as J


def obj(conn, oid, kind, name=""):
    conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) VALUES (:o, :k, 's', :v, :n)"),
                 {"o": oid, "k": kind, "v": oid.split(":", 2)[2], "n": name})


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
    assert p["counts"] == {"country": 1, "same_drug": 1, "not_drug_name": 1, "total": 3}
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
