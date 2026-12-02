"""家底页（M55-R5）要的计数：对象册里每一类对象多少个、各条说法有多少个对象有、其中中国企业多少。只读，每条查询 2 秒封顶；BioRadar 那边 60 秒内共用一份，不是每个看页面的人问一次。

只数现行对象册 atlas_objects 和 atlas_claims（M7、M10、M45、M52 在用的），不数老的 entity_dict。
还没有的数（江苏企业 M32、查到靶点的药 M24）这里不造：返回 None，页面写"还没整理"或"还没统计"。
关系图（graph）现读在用的骨架版本：版本名、版本号、启用时间，和药、基因、疾病、通路各多少个点；没有在用版本时是 None。
"""
from sqlalchemy import text

from core_engine.census import CN_CODES

KINDS = ("org", "drug", "trial", "condition", "application")
# 页面"每条记了什么"里用到的说法：每个说法有多少个对象至少有一条（页面据此判断这一项有没有数据）
PREDICATES = ("org.country", "trial.sponsor", "trial.test_drugs", "trial.conditions", "trial.phase", "trial.status",
              "trial.first_posted", "trial.site_countries")
TIMEOUT = "2s"
RANGE = {"org": ("org:", "org;"), "drug": ("drug:", "drug;"), "trial": ("trial:", "trial;"), "condition": ("condition:", "condition;"),
         "application": ("application:", "application;")}


def counts(engine=None) -> dict:
    """{"kinds": {类: 个数}, "trials_linked": 同时有申办方和试验药说法的试验数, "predicates": {说法: 对象数}, "china_orgs": 个数, "jiangsu_orgs": None, "drugs_with_target": None,
    "graph": {"name", "version", "activated_at", "nodes": {"drug", "gene", "disease", "pathway"}} | None}。
    kinds 里每一类都有（没有的是 0）。"""
    from db.session import get_engine

    with (engine or get_engine()).begin() as conn:
        conn.execute(text(f"SET LOCAL statement_timeout = '{TIMEOUT}'"))
        kinds = {kind: conn.execute(text("SELECT count(*) FROM atlas_objects WHERE object_id >= :low AND object_id < :high"),
                                    {"low": low, "high": high}).scalar_one() for kind, (low, high) in RANGE.items()}  # 编号以类名开头：主键上的一段，只读索引
        predicates = dict(conn.execute(text(
            "SELECT predicate, count(DISTINCT subject_id) FROM atlas_claims WHERE predicate = ANY(:p) GROUP BY predicate"),
            {"p": list(PREDICATES)}).all())
        china = conn.execute(text(
            "SELECT count(*) FROM (SELECT DISTINCT ON (subject_id) value->>'country' AS c, value->>'needs_review' AS r "
            "FROM atlas_claims WHERE predicate = 'org.country' ORDER BY subject_id, claim_id DESC) t "
            "WHERE upper(c) = ANY(:cn) AND COALESCE(r, 'false') <> 'true'"),  # 标了要复核的不算中国（12-01 产品，和复核前不算中国同一口径）
            {"cn": list(CN_CODES)}).scalar_one()
        linked = conn.execute(text(
            "SELECT count(*) FROM (SELECT subject_id FROM atlas_claims WHERE predicate = ANY(:p) GROUP BY subject_id "
            "HAVING count(DISTINCT predicate) = 2) t"), {"p": ["trial.sponsor", "trial.test_drugs"]}).scalar_one()
        graph = _graph(conn)
        drug_total = int(kinds.get("drug", 0))
        excluded = _drugs_excluded(conn)
        linking = _drug_linking(conn)
    kinds["drug"] = drug_total - excluded["removed"]  # 药多少个＝去重后的：不是药名的、并到别的对象上的、挂到底图同一个药的多余对象都不数（产品 12-01 夜）
    return {"kinds": {kind: int(kinds.get(kind, 0)) for kind in KINDS}, "drugs_detail": {"objects": drug_total, **excluded}, "auto_link_audit": _audit(), "drug_linking": linking, "trials_linked": int(linked),
            "predicates": {name: int(predicates.get(name, 0)) for name in PREDICATES},
            "china_orgs": int(china), "jiangsu_orgs": None, "drugs_with_target": None, "graph": graph}


def _drugs_excluded(conn) -> dict:
    """不计入"药多少个"的（产品 12-01 夜，第二轮）：① 最新一条 drug.name_check 判不是药名的；② 最新一条 drug.identity 已并到别的药对象上的（锚点是对象）；
    ③ 我们的几个药对象挂到底图上同一个药的（锚点是骨架节点，按主节点分组，每组只数一个，其余不数）。单独一个对象挂上去的照数。
    ①②都有的只减一次；③只在没被①②去掉的对象里分组。返回各项个数，either＝①②去掉的，skeleton_dup＝③多出来的，removed＝合计。"""
    row = conn.execute(text(
        "WITH latest AS (SELECT DISTINCT ON (subject_id, predicate) subject_id, predicate, value FROM atlas_claims "
        "WHERE predicate IN ('drug.name_check', 'drug.identity') ORDER BY subject_id, predicate, claim_id DESC), "
        "f AS (SELECT subject_id, (predicate = 'drug.name_check' AND value->>'verdict' = 'not_drug_name') AS no_drug, "
        "(predicate = 'drug.identity' AND value->>'status' = 'matched' AND value->'anchor'->>'type' = 'object') AS merged FROM latest), "
        "gone AS (SELECT DISTINCT subject_id FROM f WHERE no_drug OR merged), "
        "live AS (SELECT value->'anchor'->'node_ids'->>0 AS node FROM latest WHERE predicate = 'drug.identity' AND value->>'status' = 'matched' "
        "AND value->'anchor'->>'type' = 'skeleton' AND value->'anchor'->'node_ids'->>0 IS NOT NULL "
        "AND subject_id NOT IN (SELECT subject_id FROM gone)), "
        "dup AS (SELECT COALESCE(sum(n - 1), 0) AS d FROM (SELECT count(*) AS n FROM live GROUP BY node) g) "
        "SELECT (SELECT count(DISTINCT subject_id) FILTER (WHERE no_drug) FROM f) AS not_drug_name, "
        "(SELECT count(DISTINCT subject_id) FILTER (WHERE merged) FROM f) AS merged, (SELECT count(*) FROM gone) AS either, "
        "(SELECT d FROM dup) AS skeleton_dup")).mappings().one()
    out = {k: int(v or 0) for k, v in row.items()}
    out["removed"] = out["either"] + out["skeleton_dup"]
    return out


def _drug_linking(conn) -> dict:
    """页面药数旁要写的两句（字段名固定）：
    linked＝认上的药（最新一条认药说法是"对上了"、而且对上的是底图、ChEMBL 或 NCI 里的药）；
    linked_ai_pass_pending_teacher＝其中靠"AI 抽检通过、待老师复看"的小类转自动连的；linked_teacher_passed＝其中老师复看通过的；
    linked_merge_rule＝按规则并的（去剂型剂量后同名并到别的对象上），页面把它算进"认上的药"（linked 的口径不改）；
    names_unchecked＝还没核的药名数（名字过了筛、像药名、但没人也没模型核过）；names_unsure＝拿不准的药名数。"""
    row = conn.execute(text(
        "WITH i AS (SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE predicate = 'drug.identity' ORDER BY subject_id, claim_id DESC), "
        "n AS (SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE predicate = 'drug.name_check' ORDER BY subject_id, claim_id DESC), "
        "l AS (SELECT value FROM i WHERE value->>'status' = 'matched' AND value->'anchor'->>'type' IN ('skeleton', 'chembl', 'ncit')) "
        "SELECT (SELECT count(*) FROM l) AS linked, (SELECT count(*) FROM l WHERE value->>'audit_state' = 'ai_pass_pending_teacher') AS ai_pending, "
        "(SELECT count(*) FROM l WHERE value->>'audit_state' = 'passed') AS teacher_passed, "
        "(SELECT count(*) FROM i WHERE value->>'status' = 'matched' AND value->>'step' = 'merge_rule') AS merge_rule, "
        "(SELECT count(*) FROM n WHERE value->>'verdict' = 'unchecked') AS unchecked, (SELECT count(*) FROM n WHERE value->>'verdict' = 'unsure') AS unsure")).mappings().one()
    return {"linked": int(row["linked"]), "linked_ai_pass_pending_teacher": int(row["ai_pending"]), "linked_teacher_passed": int(row["teacher_passed"]),
            "linked_merge_rule": int(row["merge_rule"]),
            "names_unchecked": int(row["unchecked"]), "names_unsure": int(row["unsure"])}


def _audit() -> dict:
    """认药自动连各小类的抽检状态（页面药数旁照实写："AI 抽检通过、待老师复看"等）。账在 /data/atlas-audit/spot_check.jsonl，读不到就是空。"""
    try:
        from core_engine.drug_identity import audit_status

        return audit_status()
    except Exception:  # noqa: BLE001
        return {"subclasses": {}, "summary": {}}


GRAPH_KINDS = ("drug", "gene", "disease", "pathway")


def _graph(conn) -> dict | None:
    """在用的骨架版本（唯一索引保证最多一个）和它各类点的个数：两条查询，都按版本号限定，点数走 (版本, 类型, …) 的索引。"""
    version = conn.execute(text("SELECT version_id, name, version, activated_at FROM atlas_skeleton_versions WHERE status = 'active'")).mappings().first()
    if version is None:
        return None
    got = dict(conn.execute(text("SELECT kind, count(*) FROM atlas_skel_nodes WHERE version_id = :v GROUP BY kind"), {"v": version["version_id"]}).all())
    when = version["activated_at"]
    return {"name": version["name"], "version": version["version"], "activated_at": when.isoformat() if when else None,
            "nodes": {kind: int(got.get(kind, 0)) for kind in GRAPH_KINDS}}


PAGE = 50


def rows(kind: str, after: str | None = None, predicates: tuple = (), engine=None) -> dict:
    """小窗看表（M55-R11）：一类对象一页 PAGE 行，按对象编号往后翻（主键上的游标，不用 OFFSET；编号以类名开头，所以一类是主键里连着的一段）。
    每行是统一名称、官方编号和每个说法的最新值（说法表按对象 + 说法 + 编号的索引取最新一条）。对象册没有按入库先后的索引，这里按编号排，
    不做任意列排序、不做全表搜索。每条查询 2 秒封顶。{"rows": [...], "cursor": 最后一行的编号 | None（没有更多）}。"""
    from db.session import get_engine

    if kind not in RANGE or any(p not in PREDICATES for p in predicates):
        raise ValueError(kind)
    low, high = RANGE[kind]
    sql = ("SELECT o.object_id, o.id_scheme, o.id_value, o.name, "
           "(SELECT jsonb_object_agg(p, (SELECT c.value FROM atlas_claims c WHERE c.subject_id = o.object_id AND c.predicate = p "
           "ORDER BY c.claim_id DESC LIMIT 1)) FROM unnest(CAST(:preds AS text[])) p) AS claims "
           "FROM atlas_objects o WHERE o.kind = :k AND o.object_id > :after AND o.object_id >= :low AND o.object_id < :high "
           "ORDER BY o.object_id LIMIT :n")
    with (engine or get_engine()).begin() as conn:
        conn.execute(text(f"SET LOCAL statement_timeout = '{TIMEOUT}'"))
        got = [dict(r._mapping) for r in conn.execute(text(sql), {"k": kind, "after": after or "", "low": low, "high": high, "n": PAGE,
                                                                  "preds": list(predicates)})]
    return {"rows": [{"id_scheme": r["id_scheme"], "id_value": r["id_value"], "name": r["name"], "claims": r["claims"] or {}} for r in got],
            "cursor": got[-1]["object_id"] if len(got) == PAGE else None}
