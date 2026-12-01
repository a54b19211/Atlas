"""core_engine/objects.py 的 reset（M40-R6）：--dry-run 不删；不带参数拒绝；--confirm 删光对象和说法、留下国家缓存、
不动"说法只追加"的触发器。

跑在一个临时的测试库 atlas_test_<随机> 上：测试开始时用 sudo -u postgres 建（属主是应用账号），用 migration/versions/V019 的原文建表
（行触发器也在），结束时删掉；库名不是 atlas_test_ 开头就报错，不碰任何别的库。真库（atlas）一行不碰：
每个用例都把 db.session.get_engine 换成"一碰就报错"，要连的是测试库的引擎，显式传进去。"""
import json
import subprocess
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

import db.session
from config.settings import APP
from core_engine import objects

MIGRATION = Path(__file__).resolve().parents[1] / "migration" / "versions" / "V019__objects_claims.sql"
MIGRATION_V022 = Path(__file__).resolve().parents[1] / "migration" / "versions" / "V022__claims_dates_condition.sql"
MIGRATION_V021 = Path(__file__).resolve().parents[1] / "migration" / "versions" / "V021__sponsors.sql"


def psql(sql: str) -> None:
    """用 postgres 账号建库、删库（只给这个测试自己起名的库）。"""
    subprocess.run(["sudo", "-n", "-u", "postgres", "psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", "postgres", "-c", sql],
                   cwd="/", check=True, capture_output=True)


@pytest.fixture(autouse=True)
def no_real_database(monkeypatch):
    def refuse():
        raise AssertionError("这个测试不许连真库：引擎要显式传测试库的")

    monkeypatch.setattr(db.session, "get_engine", refuse)


@pytest.fixture
def engine():
    base = make_url(APP.DB_URL)
    assert base.host, "DB_HOST 没配（.env 或环境变量）：建不了测试库"
    name = "atlas_test_" + uuid.uuid4().hex[:10]
    psql(f'CREATE DATABASE {name} OWNER "{base.username}"')
    eng = create_engine(base.set(database=name))
    try:
        assert eng.url.database == name and name.startswith("atlas_test_")  # 先核库名，再动数据
        with eng.begin() as conn:
            conn.exec_driver_sql(MIGRATION.read_text(encoding="utf-8"))
            conn.exec_driver_sql(MIGRATION_V022.read_text(encoding="utf-8"))  # M10：说法表加两栏、kind 加 condition
            conn.exec_driver_sql(MIGRATION_V021.read_text(encoding="utf-8"))  # M7：申办方表（sync_trials 判国家要读）
            conn.exec_driver_sql(MIGRATION_V021.with_name("V065__sponsor_review_kind.sql").read_text(encoding="utf-8"))  # M68：复核来源
        yield eng
    finally:
        eng.dispose()
        assert name.startswith("atlas_test_")
        psql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def seed(eng):
    """2 个对象、3 条说法、2 条国家缓存。"""
    with eng.begin() as conn:
        for n in (1, 2):
            conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) "
                              "VALUES (:i, 'trial', 'nct', :v, '')"), {"i": f"trial:nct:NCT{n}", "v": f"NCT{n}"})
        for n, subject in ((1, 1), (2, 1), (3, 2)):
            conn.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method, version_id) "
                              "VALUES (:s, 'trial.phase', CAST(:v AS jsonb), 'registry', :ver)"),
                         {"s": f"trial:nct:NCT{subject}", "v": json.dumps([f"PHASE{n}"]), "ver": f"v{n}"})
        for name in ("jiangsu hengrui", "pfizer"):
            conn.execute(text("INSERT INTO atlas_org_country_cache (name_norm, country) VALUES (:n, 'cn')"), {"n": name})


def counts(eng):
    with eng.connect() as conn:
        return tuple(conn.execute(text(f"SELECT count(*) FROM {t}")).scalar()
                     for t in ("atlas_objects", "atlas_claims", "atlas_org_country_cache"))


def test_dry_run_counts_and_deletes_nothing(engine):
    seed(engine)
    assert objects.reset(True, engine=engine) == {"dry_run": True, "deleted": {"atlas_objects": 2, "atlas_claims": 3}}
    assert counts(engine) == (2, 3, 2)


def test_confirm_empties_objects_and_claims_and_keeps_the_country_cache(engine):
    seed(engine)
    assert objects.reset(False, engine=engine) == {"dry_run": False, "deleted": {"atlas_objects": 2, "atlas_claims": 3}}
    assert counts(engine) == (0, 0, 2)


def test_the_append_only_trigger_is_still_there_after_a_reset(engine):
    seed(engine)
    objects.reset(False, engine=engine)
    seed_one = text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value) VALUES ('trial:nct:NCT9', 'trial', 'nct', 'NCT9')")
    with engine.begin() as conn:
        conn.execute(seed_one)
        conn.execute(text("INSERT INTO atlas_claims (subject_id, predicate, value, method) "
                          "VALUES ('trial:nct:NCT9', 'trial.phase', '[]'::jsonb, 'registry')"))
    with pytest.raises(DBAPIError, match="只追加"), engine.begin() as conn:
        conn.execute(text("DELETE FROM atlas_claims"))  # 触发器没被关：逐行删仍被拒绝


def test_cli_dry_run_confirm_and_refusal(engine, monkeypatch, capsys):
    monkeypatch.setattr(db.session, "get_engine", lambda: engine)  # 命令行走的是测试库
    seed(engine)
    assert objects.main(["reset"]) == 2  # 什么参数都不带：拒绝
    assert "error" in capsys.readouterr().out and counts(engine) == (2, 3, 2)
    assert objects.main(["reset", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {
        "dry_run": True, "deleted": {"atlas_objects": 2, "atlas_claims": 3}}
    assert objects.main(["reset", "--confirm", "--dry-run"]) == 0  # 两个都带：只数不删
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["dry_run"] is True and counts(engine) == (2, 3, 2)
    assert objects.main(["reset", "--confirm"]) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {
        "dry_run": False, "deleted": {"atlas_objects": 2, "atlas_claims": 3}}
    assert counts(engine) == (0, 0, 2)
