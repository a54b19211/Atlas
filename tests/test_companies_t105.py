"""T1-05：公司角色、关系生效起止、只认官方（三分法）、范围和批号、撤回恢复。不连库：库读用一个假的连接按 SQL 认题回数。"""
from pathlib import Path

from core_engine import companies as C

RULES = C.load_rules()
ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "ontology" / "company_sample_t105.json"
XH, GM, RH = C.cn_id("山东新华制药股份有限公司"), C.cn_id("新华制药(高密)有限公司"), C.cn_id("榮華(淄博)物業服務有限公司")
KH_EN = C.en_id("Chengdu Kanghong Pharmaceutical Group Co., Ltd")
QL, QL_EN = C.cn_id("齐鲁制药有限公司"), C.en_id("Qilu Pharmaceutical Co., Ltd.")
APPS = [("application:cde_accept:A1", ["山东新华制药股份有限公司"], "v1", "2024-02-27"),
        ("application:cde_accept:A2", ["河北智恒医药科技股份有限公司", "新华制药（高密）有限公司"], "v2", "2026-01-05"),
        ("application:cde_accept:A3", ["齐鲁制药有限公司\nQilu Pharmaceutical Co., Ltd."], "v3", "2019-03-01"),
        ("application:cde_accept:A4", ["Chengdu Kanghong Pharmaceutical Group Co., Ltd"], "v4", "2020-01-01")]
EXTRA_LISTED = {"version": "t", "orgs": [
    {"name_cn": "成都康弘药业集团股份有限公司", "name_en": "Chengdu Kanghong Pharmaceutical Group Co., Ltd", "aliases": [], "exchange": "SZSE", "code": "002773"},
    {"name_cn": "江苏恒瑞医药股份有限公司", "name_en": "Jiangsu Hengrui Pharmaceuticals Co.,Ltd.", "aliases": [], "exchange": "SSE", "code": "600276"}]}
EXTRA = {"catalog": [{"version_id": "hy1", "url": "u", "approval_no": "国药准字 H10910081", "product": "尼莫地平片", "holder": "山东新华制药股份有限公司",
                      "manufacturer": "新华制药（高密）有限公司", "seen_on": "2026-12-01"}],
         "listed_verified": [{"member": "Chengdu Kanghong Pharmaceutical Group Co., Ltd", "anchor": "成都康弘药业集团股份有限公司", "code": "002773",
                              "both_in_one_doc": 3, "example": [["fv1", "2026年半年度报告"]]},
                             {"member": "Jiangsu Hengrui Pharmaceuticals Co.,Ltd.", "anchor": "江苏恒瑞医药股份有限公司", "code": "600276", "both_in_one_doc": 0}]}


class _R:
    def __init__(self, rows=None, scalar=None):
        self.rows, self._scalar = rows or [], scalar

    def all(self):
        return list(self.rows)

    def __iter__(self):
        return iter(self.rows)

    def scalar(self):
        return self._scalar


class FakeConn:
    """只认 build_plan 会问的几种 SQL。"""

    def execute(self, stmt, params=None):
        sql, p = str(stmt), (params or {}).get("p")
        if "source_date" in sql and p == "app.companies":
            return _R([(s, v, vid, d) for s, v, vid, d in APPS])
        if "count(*) FROM atlas_objects" in sql:
            return _R(scalar=len(APPS))
        return _R([])


def plan():
    listed = C.load_listed(C.LISTED_FILE.parent / "company_sample_t105.json")
    listed = {**listed, "orgs": listed["orgs"] + EXTRA_LISTED["orgs"]}
    return C.build_plan(FakeConn(), RULES, listed=listed, extra=EXTRA)


def empty_latest():
    return {**{p: {} for p in C.REL_PREDICATES}, "objects": set()}


def test_sample_file_is_valid_and_every_fact_carries_a_collected_source():
    s = C.load_listed(SAMPLE)
    ev = s["orgs"][0]["evidence"]
    assert {"name_cn", "name_en", "aliases", "uscc", "code"} <= set(ev)
    for e in [ev["name_cn"], ev["name_en"], ev["uscc"], ev["code"], *ev["aliases"].values()]:
        assert len(e["version_id"]) == 64 and e["quote"] and e["level"] and e["page"]
    subs = s["orgs"][0]["subsidiaries"]
    assert [x["name_cn"] for x in subs] == ["新华制药（高密）有限公司", "榮華（淄博）物業服務有限公司"]
    assert subs[1]["valid"]["to"]["not_after"] == "2024-12-31" and subs[0]["valid"]["to"] is None   # 原件没写终止就不写


def test_three_way_only_collected_official_pairs_auto_link():
    pl = plan()
    cls = {(x["member"], x["evidence_kind"]): x["class"] for x in pl["three_way"]}
    assert cls[(C.cn_id("新华制药"), "official_doc")] == "①"            # 样本：证券简称，原件同一行
    assert cls[(KH_EN, "listed_verified")] == "①"                       # 名单抄的，已采原件核到，且库里出现过
    assert cls[(C.en_id("Jiangsu Hengrui Pharmaceuticals Co.,Ltd."), "listed")] == "③"   # 没核到、库里也没有
    assert cls[(QL_EN, "same_record")] == "②"                            # 规则切出来的中英并写：只当候选
    assert QL_EN not in pl["same_as"] and KH_EN in pl["same_as"]
    cand = [c for c in pl["candidates"] if {c["subject"], c["other"]} == {QL, QL_EN}]
    assert cand and cand[0]["source"] == "same_record"
    assert pl["same_as"][C.cn_id("山東新華製藥股份有限公司")]["anchor"] == XH
    assert pl["same_as"][C.cn_id("新華(淄博)置業有限公司")]["anchor"] == RH   # 曾用名，原件写明
    assert pl["member_of"][GM]["group"] == XH and pl["member_of"][RH]["group"] == XH and GM not in pl["same_as"]   # 子公司连到母公司，不并


def test_relations_carry_validity_and_roles_are_kept_apart():
    pl = plan()
    assert pl["member_of"][GM]["valid"] == {"from": "未知", "to": "未知", "proven_on": "2024-01-23", "basis": pl["member_of"][GM]["valid"]["basis"]}
    assert pl["member_of"][RH]["valid"]["to"]["not_before"] == "2024-10-29"
    assert pl["uscc"]["91370300164103727C"]["level"] == "硬编号" and pl["uscc"]["91370303567705933M"]["mains"] == [RH]
    assert pl["uscc"].get("9132070070404786XB") is None   # 名单的恒瑞不在这份测试名单里
    assert {(k[1], v["level"]) for k, v in pl["listing"].items() if k[0] == XH} == {("SZSE:000756", "硬编号"), ("HKEX:00719", "硬编号")}
    assert sorted((r["org"], r["role"]) for r in pl["roles"]) == sorted([(XH, "持有人"), (GM, "生产企业")])


def test_scope_rows_batch_and_digest():
    pl = C.scope_plan(plan(), C.expand_scope(plan(), {XH}))
    assert {GM, RH, C.cn_id("新华制药"), C.en_id("Shandong Xinhua Pharmaceutical Company Limited")} <= set(pl["objects"])
    assert QL not in pl["objects"] and C.cn_id("河北智恒医药科技股份有限公司") not in pl["objects"]
    objs, rows, rep = C.plan_rows(pl, RULES, empty_latest(), batch="T1-05-test", by="组长")
    refs = {r["subject_id"]: r["value"] for r in rows if r["predicate"] == "app.company_ref"}
    assert set(refs) == {"application:cde_accept:A1", "application:cde_accept:A2"}
    assert refs["application:cde_accept:A2"]["orgs"] == [GM] and refs["application:cde_accept:A2"]["partial"] is True
    assert refs["application:cde_accept:A1"]["role"] == "申请人" and refs["application:cde_accept:A1"]["role_field"] == "企业名称"
    assert refs["application:cde_accept:A1"]["valid"]["proven_on"] == "2024-02-27" and refs["application:cde_accept:A1"]["valid"]["to"] == "未知"
    roles = [r["value"] for r in rows if r["predicate"] == "org.catalog_role"]
    assert {(v["role"], v["product_object_id"]) for v in roles} == {("持有人", "product:approval_cn:国药准字H10910081"),
                                                                   ("生产企业", "product:approval_cn:国药准字H10910081")}
    assert all(r["value"]["batch"] == "T1-05-test" for r in rows)
    assert sum(r["predicate"] == "org.batch_state" for r in rows) == len(objs) == rep["objects_new"]
    assert C.rows_digest(objs, rows) == C.rows_digest(*C.plan_rows(pl, RULES, empty_latest(), batch="T1-05-test", by="组长")[:2])
    # 重跑：库里已经是这些值就一条不加（批号行另算）
    latest = empty_latest()
    for r in rows:
        k = C.claim_key(r["predicate"], r["subject_id"], r["value"])
        latest.setdefault(r["predicate"], {})[k[0] if r["predicate"] not in C.MULTI_KEY else (k[0], k[2])] = (r["value"], "registry")
    latest["objects"] = {o["object_id"] for o in objs}
    assert C.plan_rows(pl, RULES, latest, batch="T1-05-test", by="组长")[1] == []


def test_pick_pairs_is_random_but_repeatable():
    pl = plan()
    pool = C.pick_pairs(pl, None, 1)
    a, b = C.pick_pairs(pl, 2, 7), C.pick_pairs(pl, 2, 7)
    assert a == b and len(a) == 2 and all(x in pool for x in a) and all(x["class"] in ("①", "②") for x in pool)


def test_retract_restores_prior_or_tombstones_and_leaves_later_human_claims_alone():
    B = "T1-05-test"
    bc = [(10, "application:cde_accept:A1", "app.company_ref", {"orgs": [XH], "batch": B}, "registry"),
          (11, GM, "org.member_of", {"group": {"object_id": XH}, "status": "matched", "batch": B}, "registry"),
          (12, XH, "org.catalog_role", {"key": "持有人|国药准字H10910081", "status": "matched", "batch": B}, "registry"),
          (13, QL, "org.same_as_candidate", {"object_id": QL_EN, "status": "待人核", "batch": B}, "registry")]
    hist = {C.claim_key(p, s, v): [(cid, v, m)] for cid, s, p, v, m in bc}
    hist[C.claim_key("app.company_ref", "application:cde_accept:A1", {})].insert(0, (5, {"orgs": ["org:registry_name:old"]}, "registry"))
    hist[C.claim_key("org.same_as_candidate", QL, {"object_id": QL_EN})].append((20, {"object_id": QL_EN, "status": "确认不同"}, "reviewed"))
    rows, skipped = C.retract_rows(bc, hist, B, "组长", "抽检没过")
    got = {(r["subject_id"], r["predicate"]): r["value"] for r in rows}
    assert got[("application:cde_accept:A1", "app.company_ref")]["orgs"] == ["org:registry_name:old"]   # 回到这一批之前
    assert got[(GM, "org.member_of")]["status"] == "revoked" and got[(XH, "org.catalog_role")]["key"] == "持有人|国药准字H10910081"
    assert all(v["retracts"] == B and "batch" not in v for v in got.values())
    assert [s["predicate"] for s in skipped] == ["org.same_as_candidate"]   # 人后来判过的不撤
    for i, r in enumerate(rows):
        hist[C.claim_key(r["predicate"], r["subject_id"], r["value"])].append((100 + i, r["value"], r["method"]))
    back = C.restore_rows(bc, hist, B, "组长")
    assert len(back) == 3 and all(r["value"]["batch"] == B and r["value"]["restores"] == B for r in back)


def test_valid_of_never_claims_still_valid():
    v = C.valid_of(None)
    assert v["from"] == v["to"] == v["proven_on"] == "未知"
    assert C.valid_of({"to": {"not_before": "2024-10-29", "not_after": "2024-12-31"}}, proven_on="2024-10-29")["proven_on"] == "2024-10-29"
