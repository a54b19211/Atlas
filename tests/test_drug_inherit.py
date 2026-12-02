"""M69 第二段：新来的同写法自动连（drug_identity.inherit / write_identity / cn_generic.write_identity_conn / revert_inherited）。
借 test_drug_link 的 world（Gabapentin 1200mg/day 一个写法两个药对象），跑在一次性测试库。"""
import json
from pathlib import Path

from sqlalchemy import text
from test_drug_link import FOL, REP, submit  # noqa: F401
from test_drug_link import world  # noqa: F401  (fixture)
from test_drug_link import latest
from test_objects_reset import engine, no_real_database  # noqa: F401  (fixtures)
from test_submissions import obj

from core_engine import cn_generic as cg
from core_engine import drug_identity as di
from core_engine import judgments
from core_engine import submissions as S

NEW = "drug:name:gabapentin-1200-mg-day"  # 同写法（去大小写、空格、标点后相同）的新来者
PROGRAM = {"anchor": {"type": "new"}, "status": "new", "step": "new", "reason": "程序：骨架里没有", "matched_name": "", "candidates": [], "checks": {}}


def confirm(eng):
    sid = submit(eng)["id"]
    return S.approve(sid, decided_by="u9teach", engine=eng)["judgment_id"]


def add(eng, oid, name):
    with eng.begin() as c:
        obj(c, oid, "drug", name)


def run(eng, oid, ident=None):
    return di.write_identity(eng, {oid: {"identity": dict(ident or PROGRAM), "method": "registry"}})


def test_a_new_object_with_a_confirmed_spelling_inherits_the_human_result_and_keeps_the_program_result(world):
    jid = confirm(world)
    add(world, NEW, "gabapentin-1200 MG/day")
    assert run(world, NEW) == 1
    got = latest(world, NEW)
    v, rep = got["value"], latest(world, REP)["value"]
    assert got["method"] == "reviewed" and v["step"] == "review_inherit" and v["status"] == "matched"
    assert v["anchor"] == rep["anchor"] and v["judgment_id"] == jid and v["follows"] == REP
    assert v["auto"] == PROGRAM and v["auto_method"] == "registry" and "同写法" in v["reason"]
    assert run(world, NEW) == 0  # 再跑不涨行（已是 reviewed，不盖）


def test_not_inherited_without_a_confirmed_spelling_for_chinese_only_names_and_for_conflicts(world):
    confirm(world)
    add(world, "drug:name:other", "Zzqx other")
    add(world, "drug:name:cn", "加巴喷丁")
    for oid in ("drug:name:other", "drug:name:cn"):
        run(world, oid)
        assert latest(world, oid)["method"] == "registry" and latest(world, oid)["value"]["step"] == "new"
    with world.connect() as c:
        assert di.confirmed_spelling(c, "") is None  # 纯中文名 key 为空，不收
    # 同写法出现两个不同锚点：不连
    add(world, "drug:name:gab-other", "GABAPENTIN 1200 mg day")
    jid = latest(world, REP)["value"]["judgment_id"]
    with world.begin() as c:
        c.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES ('drug:name:gab-other', 'drug.identity', CAST(:v AS jsonb), 'reviewed')"),
                  {"v": json.dumps({**latest(world, REP)["value"], "anchor": {"type": "ncit", "code": "C1"}, "judgment_id": jid, "step": "review"})})
    add(world, NEW, "gabapentin-1200 MG/day")
    run(world, NEW)
    assert latest(world, NEW)["method"] == "registry"
    with world.connect() as c:
        assert di.confirmed_spellings(c)["gabapentin1200mgday"] == "conflict"


def test_a_revoked_confirmation_is_not_inherited_and_revert_restores_the_inherited_ones(world):
    jid = confirm(world)
    add(world, NEW, "gabapentin-1200 MG/day")
    run(world, NEW)
    assert latest(world, NEW)["value"]["step"] == "review_inherit"
    rv = judgments.do_revoke(engine=world, judgment_id=jid, note="连错了", by="u9teach")
    assert rv["effects"]["inherited_reverted"] == 1  # 撤销时 judgments.revoke 已调 revert_inherited（核心组接上）
    with world.begin() as c:
        assert di.revert_inherited(c, jid, rv["judgment_id"]) == []  # 已回去，不重复
    now = latest(world, NEW)
    assert now["method"] == "registry" and now["value"]["step"] == "new" and now["value"]["restored_by"] == rv["judgment_id"]
    with world.connect() as c:
        assert di.confirmed_spellings(c) == {}
    add(world, "drug:name:later", "Gabapentin 1200 mg/day")
    run(world, "drug:name:later")
    assert latest(world, "drug:name:later")["method"] == "registry"


def test_chinese_generic_path_inherits_too_and_objects_option_filters(world):
    jid = confirm(world)
    add(world, NEW, "gabapentin-1200 MG/day")
    with world.begin() as c:
        cg.write_identity_conn(c, NEW, {"identity": dict(PROGRAM), "method": "registry"}, {})
    v = latest(world, NEW)["value"]
    assert v["step"] == "review_inherit" and v["judgment_id"] == jid and v["auto"] == PROGRAM
    # --objects：只留指定的药对象（drugs_from_atlas 的过滤）
    with world.begin() as c:
        c.exec_driver_sql((Path(__file__).resolve().parents[1] / "migration" / "versions" / "V020__census.sql").read_text(encoding="utf-8"))
        c.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) VALUES ('trial:nct:NCT01', 'trial.test_drugs', CAST(:v AS jsonb), 'registry')"),
                  {"v": json.dumps({"drugs": [{"object_id": REP, "name": "x"}, {"object_id": FOL, "name": "y"}]})})
    with world.connect() as c:
        drugs, _ = di.drugs_from_atlas(c, di.load_config(), None, [FOL])
    assert [d["object_id"] for d in drugs] == [FOL]
