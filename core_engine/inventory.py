"""家底页（M55-R5）要的计数：对象册里每一类对象多少个、各条说法有多少个对象有、其中中国企业多少。只读，每条查询 5 秒封顶。

只数现行对象册 atlas_objects 和 atlas_claims（M7、M10、M45、M52 在用的），不数老的 entity_dict。
还没有的数（江苏企业 M32、查到靶点的药 M24、关系图 M54）这里不造：返回 None，页面写"还没整理"或"还没统计"。
"""
from sqlalchemy import text

from core_engine.census import CN_CODES

KINDS = ("org", "drug", "trial", "condition", "application")
# 页面"每条记了什么"里用到的说法：每个说法有多少个对象至少有一条（页面据此判断这一项有没有数据）
PREDICATES = ("org.country", "trial.sponsor", "trial.test_drugs", "trial.conditions", "trial.phase", "trial.status",
              "trial.first_posted", "trial.site_countries")
TIMEOUT = "5s"


def counts(engine=None) -> dict:
    """{"kinds": {类: 个数}, "predicates": {说法: 对象数}, "china_orgs": 个数, "jiangsu_orgs": None, "drugs_with_target": None, "graph": None}。
    kinds 里每一类都有（没有的是 0）。"""
    from db.session import get_engine

    with (engine or get_engine()).begin() as conn:
        conn.execute(text(f"SET LOCAL statement_timeout = '{TIMEOUT}'"))
        kinds = dict(conn.execute(text("SELECT kind, count(*) FROM atlas_objects GROUP BY kind")).all())
        predicates = dict(conn.execute(text(
            "SELECT predicate, count(DISTINCT subject_id) FROM atlas_claims WHERE predicate = ANY(:p) GROUP BY predicate"),
            {"p": list(PREDICATES)}).all())
        china = conn.execute(text(
            "SELECT count(*) FROM (SELECT DISTINCT ON (subject_id) value->>'country' AS c FROM atlas_claims "
            "WHERE predicate = 'org.country' ORDER BY subject_id, claim_id DESC) t WHERE upper(c) = ANY(:cn)"),
            {"cn": list(CN_CODES)}).scalar_one()
    return {"kinds": {kind: int(kinds.get(kind, 0)) for kind in KINDS},
            "predicates": {name: int(predicates.get(name, 0)) for name in PREDICATES},
            "china_orgs": int(china), "jiangsu_orgs": None, "drugs_with_target": None, "graph": None}
