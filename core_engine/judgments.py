"""人的判断写回对象（M60）。第一批两种：复核一家公司的国别；确认两个药对象是不是同一个。
每次判断在说法表里同事务追加两类说法（来路都是 reviewed，旧的一条不改不删）：
  留痕说法 human.judgment——谁、哪天、备注、判了什么、盖掉了哪条、因此影响多少试验；
  效力说法——国别是 org.country；同一个药是被并走那个药对象的 drug.identity（锚点是对象）和两边的 drug.possibly_same。
读侧都是"最新一条算数"，所以读侧代码不用改。撤销＝再追加一条 human.judgment（action=revoke），并把被盖掉的值原样再追加一遍。
国别另有一个落点：申办方表的 reviewed 三栏（试验接口读它），同事务一起写，撤销时恢复判断前的样子。
扩展位：JUDGMENT_KINDS 里每一种判断是一个函数；M66 的"两家公司是同一家/不是/是子公司"加一种即可，留痕、撤销、清单不用改。
接口见 api/routers/judgments.py；不写库的部分（清单、留痕）只读。
"""
import json
import re
from datetime import UTC, datetime

from sqlalchemy import text

SQL_TIMEOUT = "30s"
KIND_COUNTRY, KIND_SAME_DRUG = "country", "same_drug"
PENDING_KINDS = ("country", "same_drug", "not_drug_name", "same_company")
PENDING_STATUS = "待人核"
CONFIRMED_SAME, CONFIRMED_DIFFERENT, REVOKED_STATUS = "已确认同一个", "确认不同", "已撤销"
MAX_CHAIN = 5


class JudgmentError(Exception):
    """可以直接回给人看的错误；code 给程序分支用。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


# ── 小工具 ────────────────────────────────────────────────────────────
def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _insert(conn, subject: str, predicate: str, value: dict, quote: str = "", method: str = "reviewed") -> int:
    """直接追加一条说法并回编号。判断一律写，不走"和最新一条一样就不写"的去重（判断本身要留痕）。"""
    return conn.execute(text(
        "INSERT INTO atlas_claims (subject_id, predicate, value, method, version_id, quote) "
        "VALUES (:s, :p, CAST(:v AS jsonb), :m, NULL, :q) RETURNING claim_id"),
        {"s": subject, "p": predicate, "v": json.dumps(value, ensure_ascii=False), "m": method, "q": (quote or "")[:300]}).scalar_one()


def _latest(conn, subject: str, predicate: str) -> dict | None:
    row = conn.execute(text("SELECT claim_id, value, method FROM atlas_claims WHERE subject_id=:s AND predicate=:p "
                            "ORDER BY claim_id DESC LIMIT 1"), {"s": subject, "p": predicate}).mappings().first()
    return dict(row) if row else None


def _need_note(note: str, by: str) -> str:
    note = (note or "").strip()
    if not note:
        raise JudgmentError("note_required", "备注必填：写一句为什么这样判")
    if not (by or "").strip():
        raise JudgmentError("by_required", "没有操作人")
    return note[:500]


def _object(conn, object_id: str, kind: str) -> dict:
    row = conn.execute(text("SELECT object_id, kind, id_scheme, id_value, name FROM atlas_objects WHERE object_id=:o"),
                       {"o": object_id}).mappings().first()
    if not row or row["kind"] != kind:
        raise JudgmentError("no_such_object", f"没有这个{'公司' if kind == 'org' else '药'}对象")
    return dict(row)


def _timeout(conn):
    conn.execute(text(f"SET LOCAL statement_timeout = '{SQL_TIMEOUT}'"))


# ── 影响面：试验 ──────────────────────────────────────────────────────
def org_trials(conn, org_ids: list[str] | None = None) -> dict[str, list[str]]:
    """公司 -> 主申办的试验登记号（每个试验取最新一条 trial.sponsor）。org_ids 空＝全部。"""
    rows = conn.execute(text(
        "SELECT t.org, array_agg(t.nct ORDER BY t.nct) FROM ("
        " SELECT value->>'object_id' AS org, split_part(subject_id, ':', 3) AS nct FROM ("
        "  SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE predicate = 'trial.sponsor' "
        "  ORDER BY subject_id, claim_id DESC) s) t "
        "WHERE (CAST(:o AS text[]) IS NULL OR t.org = ANY(CAST(:o AS text[]))) GROUP BY t.org"),
        {"o": org_ids}).all()
    return {r[0]: list(r[1]) for r in rows}


def drug_trials(conn, drug_ids: list[str] | None = None) -> dict[str, list[str]]:
    """药对象 -> 试验组里有它的试验登记号（每个试验取最新一条 trial.test_drugs）。"""
    rows = conn.execute(text(
        "SELECT t.drug, array_agg(DISTINCT t.nct) FROM ("
        " SELECT d->>'object_id' AS drug, split_part(subject_id, ':', 3) AS nct FROM ("
        "  SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE predicate = 'trial.test_drugs' "
        "  ORDER BY subject_id, claim_id DESC) s, jsonb_array_elements(COALESCE(s.value->'drugs', '[]'::jsonb)) d) t "
        "WHERE (CAST(:o AS text[]) IS NULL OR t.drug = ANY(CAST(:o AS text[]))) GROUP BY t.drug"),
        {"o": drug_ids}).all()
    return {r[0]: sorted(r[1]) for r in rows}


def impact(kind: str, object_id: str, engine=None) -> dict:
    """GET /impact/{org|drug}/{id}：给雷达算"哪些本周信号要重判"用。"""
    from db.session import get_engine

    with (engine or get_engine()).connect() as conn:
        _timeout(conn)
        got = (org_trials(conn, [object_id]) if kind == "org" else drug_trials(conn, [object_id])).get(object_id, [])
    return {"object_id": object_id, "kind": kind, "ncts": got, "trials": len(got)}


def drug_count(conn) -> int:
    """"药多少个"，和家底计数同一个口径（inventory._drugs_excluded）。"""
    from core_engine import inventory

    total = conn.execute(text("SELECT count(*) FROM atlas_objects WHERE object_id >= 'drug:' AND object_id < 'drug;'")).scalar_one()
    return int(total) - inventory._drugs_excluded(conn)["removed"]


# ── 国别 ──────────────────────────────────────────────────────────────
def _sponsor_row(conn, org: dict):
    return conn.execute(text(
        "SELECT name_norm, country, country_method, needs_review, reviewed_country, reviewed_evidence, reviewed_at "
        "FROM atlas_sponsors WHERE name_norm = :n"), {"n": org["id_value"]}).mappings().first()


def _is_china(country, needs_review, reviewed_country=None) -> bool:
    from core_engine import census

    return census.is_china_sponsor(country or "", bool(needs_review), reviewed_country)


def _ensure_org(conn, org_id: str) -> dict:
    """org 对象不存在、但申办方表里有这个名：先补建对象（现有的 census.review 在这种情况下不写说法）。"""
    row = conn.execute(text("SELECT 1 FROM atlas_objects WHERE object_id=:o AND kind='org'"), {"o": org_id}).first()
    if not row and org_id.startswith("org:registry_name:"):
        norm = org_id.split(":", 2)[2]
        sp = conn.execute(text("SELECT name FROM atlas_sponsors WHERE name_norm=:n"), {"n": norm}).first()
        if sp:
            conn.execute(text("INSERT INTO atlas_objects (object_id, kind, id_scheme, id_value, name) "
                              "VALUES (:o, 'org', 'registry_name', :v, :n) ON CONFLICT (object_id) DO NOTHING"),
                         {"o": org_id, "v": norm, "n": sp[0]})
    return _object(conn, org_id, "org")


def judge_country(conn, *, org_id: str, country: str, province: str = "", city: str = "", note: str, by: str,
                  expect_claim_id: int | None = None, **_) -> dict:
    note = _need_note(note, by)
    country = (country or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", country):
        raise JudgmentError("bad_country", "国家要写两位代码，如 CN、US")
    org = _ensure_org(conn, org_id)
    prev = _latest(conn, org_id, "org.country")
    if expect_claim_id is not None and (prev["claim_id"] if prev else None) != expect_claim_id:
        raise JudgmentError("changed", "这家公司的国别刚被别人改过，请刷新再看")
    sp = _sponsor_row(conn, org)
    pv = (prev or {}).get("value") or {}
    before_country = (sp["reviewed_country"] or sp["country"]) if sp else pv.get("country")
    before_review = bool(sp["needs_review"]) if sp else bool(pv.get("needs_review"))
    before_china = _is_china(sp["country"], sp["needs_review"], sp["reviewed_country"]) if sp else _is_china(pv.get("country"), before_review)
    after_china = _is_china(country, False, country)
    ncts = org_trials(conn, [org_id]).get(org_id, [])
    restore = {"claim": {"predicate": "org.country", "value": pv, "method": (prev or {}).get("method") or "model"} if prev else None,
               "sponsor": ({k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in sp.items()
                            if k in ("needs_review", "reviewed_country", "reviewed_evidence", "reviewed_at")} if sp else None)}
    jv = {"kind": KIND_COUNTRY, "action": "confirm", "by": by, "at": _now(), "note": note, "object": org_id, "other": None,
          "target": {"country": country, "province": province.strip(), "city": city.strip()},
          "prev_claim_id": prev["claim_id"] if prev else None, "restore": restore,
          "before": {"country": before_country, "needs_review": before_review, "china": before_china},
          "after": {"country": country, "needs_review": False, "china": after_china},
          "effects": {"trials": len(ncts), "china_changed": before_china != after_china}}
    jid = _insert(conn, org_id, "human.judgment", jv, note)
    value = {"country": country, "by": by, "at": jv["at"], "note": note, "judgment_id": jid}
    if province.strip():
        value["province"] = province.strip()
    if city.strip():
        value["city"] = city.strip()
    _insert(conn, org_id, "org.country", value, note)
    if sp:  # 和 census.review 同一写法，省市放在说法里，不进 reviewed_evidence（那一栏有"中美双总部"前缀的含义）
        conn.execute(text("UPDATE atlas_sponsors SET reviewed_country=:c, reviewed_evidence=:e, reviewed_at=NOW(), needs_review=FALSE "
                          "WHERE name_norm=:n"), {"c": country, "e": note, "n": org["id_value"]})
    return {"judgment_id": jid, "before": jv["before"], "after": jv["after"],
            "affected": {"trials": ncts[:500], "trials_n": len(ncts), "china_orgs_delta": int(after_china) - int(before_china),
                         "scope": "org", "object_id": org_id}}


# ── 同一个药 ──────────────────────────────────────────────────────────
def _final_target(conn, drug_id: str) -> str:
    """药 X 若已并到别的对象上，顺着锚点找到最后那个（最多 5 步），别人再并上来就并到最后那个。"""
    seen = [drug_id]
    for _ in range(MAX_CHAIN):
        row = _latest(conn, seen[-1], "drug.identity")
        v = (row or {}).get("value") or {}
        a = v.get("anchor") or {}
        if v.get("status") == "matched" and a.get("type") == "object" and a.get("object_id") and a["object_id"] not in seen:
            seen.append(a["object_id"])
        else:
            break
    return seen[-1]


def default_keep(conn, a: dict, b: dict) -> str:
    """默认留谁：试验多的一边；一样多留名字短的；再一样留编号小的。人可以换（入参 keep）。"""
    t = drug_trials(conn, [a["object_id"], b["object_id"]])
    key = lambda o: (-len(t.get(o["object_id"], [])), len(o["name"] or o["id_value"]), o["object_id"])  # noqa: E731
    return sorted((a, b), key=key)[0]["object_id"]


def judge_same_drug(conn, *, drug_a: str, drug_b: str, verdict: str, keep: str | None = None, note: str, by: str,
                    expect_claim_id: int | None = None, **_) -> dict:
    note = _need_note(note, by)
    if verdict not in ("same", "different"):
        raise JudgmentError("bad_verdict", "verdict 只能是 same 或 different")
    if drug_a == drug_b:
        raise JudgmentError("same_object", "两个编号是同一个对象")
    a, b = _object(conn, drug_a, "drug"), _object(conn, drug_b, "drug")
    before_n = drug_count(conn)
    restore, effects = [], {}
    judged = a["object_id"]
    if verdict == "same":
        keep = keep or default_keep(conn, a, b)
        if keep not in (drug_a, drug_b):
            raise JudgmentError("bad_keep", "keep 要是这两个药之一")
        loser = drug_b if keep == drug_a else drug_a
        main = _final_target(conn, keep)
        if main == loser:
            raise JudgmentError("cycle", "留下的那个已经并到另一个上了，会绕成圈；请反过来选")
        prev = _latest(conn, loser, "drug.identity")
        if expect_claim_id is not None and (prev["claim_id"] if prev else None) != expect_claim_id:
            raise JudgmentError("changed", "这个药刚被别人改过，请刷新再看")
        if prev and prev["method"] == "reviewed" and ((prev["value"].get("anchor") or {}).get("object_id") == main):
            raise JudgmentError("already", "已经确认过并在一起了")
        judged = loser
        restore.append({"subject": loser, "predicate": "drug.identity", "value": (prev or {}).get("value"),
                        "method": (prev or {}).get("method") or "model"})
        t = drug_trials(conn, [loser])
        effects = {"trials": len(t.get(loser, [])), "merged_from": loser, "merged_into": main}
    for subj in (drug_a, drug_b):
        p = _latest(conn, subj, "drug.possibly_same")
        restore.append({"subject": subj, "predicate": "drug.possibly_same", "value": (p or {}).get("value"),
                        "method": (p or {}).get("method") or "registry"})
    jv = {"kind": KIND_SAME_DRUG, "action": "confirm" if verdict == "same" else "deny", "by": by, "at": _now(), "note": note,
          "object": judged, "other": drug_b if judged == drug_a else drug_a, "target": {"verdict": verdict, "keep": keep, "pair": [drug_a, drug_b]},
          "restore": restore, "effects": effects}
    jid = _insert(conn, judged, "human.judgment", jv, note)
    if verdict == "same":
        main_obj = _object(conn, effects["merged_into"], "drug")
        ident = {"anchor": {"type": "object", "object_id": main_obj["object_id"]}, "status": "matched", "step": "review",
                 "reason": f"人工复核（{by}）：{note}", "matched_name": main_obj["name"], "candidates": [],
                 "checks": {"tumor_class": "na", "form": "na"}, "judgment_id": jid}
        _insert(conn, judged, "drug.identity", ident, note)
    status = CONFIRMED_SAME if verdict == "same" else CONFIRMED_DIFFERENT
    for subj, other in ((drug_a, drug_b), (drug_b, drug_a)):
        _insert(conn, subj, "drug.possibly_same", {"object_id": other, "status": status, "evidence": note, "by": by,
                                                   "at": jv["at"], "judgment_id": jid}, note)
    after_n = drug_count(conn)
    return {"judgment_id": jid, "merged": ({"from": effects["merged_from"], "into": effects["merged_into"]} if verdict == "same" else None),
            "drug_count_before": before_n, "drug_count_after": after_n,
            "affected": {"trials_n": effects.get("trials", 0), "scope": "drug", "object_id": judged,
                         "trials": drug_trials(conn, [judged]).get(judged, [])[:500] if verdict == "same" else []}}


# ── 撤销 ──────────────────────────────────────────────────────────────
def _effect_is_latest(conn, j: dict, jid: int) -> bool:
    """这条判断的效力说法现在还是各自谓词上最新一条（没被后来的判断盖掉），才许撤。"""
    checks = [(c["subject"], c["predicate"]) for c in j.get("checks") or []]  # 新种类的判断自己记要查哪几条
    if checks:
        pass
    elif j["kind"] == KIND_COUNTRY:
        checks.append((j["object"], "org.country"))
    else:
        if j["action"] == "confirm":
            checks.append((j["object"], "drug.identity"))
        checks += [(s, "drug.possibly_same") for s in j["target"]["pair"]]
    for subj, pred in checks:
        row = _latest(conn, subj, pred)
        if not row or (row["value"] or {}).get("judgment_id") != jid:
            return False
    return True


def revoke(conn, *, judgment_id: int, note: str, by: str, **_) -> dict:
    note = _need_note(note, by)
    row = conn.execute(text("SELECT subject_id, value FROM atlas_claims WHERE claim_id=:i AND predicate='human.judgment'"),
                       {"i": judgment_id}).first()
    if not row:
        raise JudgmentError("no_such_judgment", "没有这条判断")
    j = row[1]
    if j["action"] == "revoke":
        raise JudgmentError("is_revoke", "这条本身就是撤销，不能再撤")
    if conn.execute(text("SELECT 1 FROM atlas_claims WHERE predicate='human.judgment' AND value->>'revokes' = :i LIMIT 1"),
                    {"i": str(judgment_id)}).first():
        raise JudgmentError("already_revoked", "这条判断已经撤销过了")
    if not _effect_is_latest(conn, j, judgment_id):
        raise JudgmentError("not_latest", "后来又有判断盖在它上面，先撤后面的")
    before_n = drug_count(conn) if j["kind"] == KIND_SAME_DRUG else None
    rv = {"kind": j["kind"], "action": "revoke", "by": by, "at": _now(), "note": note, "object": j["object"], "other": j.get("other"),
          "revokes": str(judgment_id), "target": j.get("target"), "effects": j.get("effects")}
    rid = _insert(conn, j["object"], "human.judgment", rv, note)
    restored = []
    if j["kind"] == KIND_COUNTRY:
        r = j["restore"]
        if r["claim"]:
            _insert(conn, j["object"], "org.country", {**r["claim"]["value"], "restored_by": rid}, note, method=r["claim"]["method"])
        else:
            _insert(conn, j["object"], "org.country", {"country": "unknown", "needs_review": True, "reason": "人工判断已撤销", "restored_by": rid},
                    note, method="model")
        sp = r["sponsor"]
        if sp:
            conn.execute(text("UPDATE atlas_sponsors SET reviewed_country=:c, reviewed_evidence=:e, reviewed_at=CAST(:t AS timestamptz), needs_review=:n "
                              "WHERE name_norm=:k"),
                         {"c": sp["reviewed_country"], "e": sp["reviewed_evidence"], "t": sp["reviewed_at"], "n": sp["needs_review"],
                          "k": j["object"].split(":", 2)[2]})
        restored.append({"predicate": "org.country"})
    else:
        for r in j["restore"]:
            v = r["value"] or _blank(r["predicate"], r["subject"], j)
            _insert(conn, r["subject"], r["predicate"], {**v, "restored_by": rid}, note, method=r["method"])
            restored.append({"predicate": r["predicate"], "subject": r["subject"]})
    out = {"judgment_id": rid, "revokes": judgment_id, "restored": restored,
           "affected": {"scope": "drug" if j["kind"] == KIND_SAME_DRUG else "org", "object_id": j["object"],
                        "trials_n": (j.get("effects") or {}).get("trials", 0), "trials": []}}
    if before_n is not None:
        out.update(drug_count_before=before_n, drug_count_after=drug_count(conn))
    if j["kind"] == KIND_COUNTRY:
        out["china_changed"] = bool((j.get("effects") or {}).get("china_changed"))
        out["affected"]["trials"] = org_trials(conn, [j["object"]]).get(j["object"], [])[:500]
    return out


def _blank(predicate: str, subject: str, j: dict) -> dict:
    """撤销时，被盖掉的位置原来什么都没有：还原成一条读侧会当作"没有结论"的说法。"""
    other = [x for x in (j.get("target") or {}).get("pair", []) if x != subject]
    if predicate == "drug.identity":
        return {"anchor": {"type": "new"}, "status": "human", "step": "review", "reason": "人工判断已撤销，回到待人核",
                "matched_name": "", "candidates": [], "checks": {"tumor_class": "na", "form": "na"}}
    if predicate == "drug.possibly_same":
        return {"object_id": other[0] if other else None, "status": REVOKED_STATUS}
    if predicate == "org.same_as":
        return {"anchor": None, "evidence_kind": "revoked"}
    if predicate == "org.member_of":
        return {"group": None, "evidence_kind": "revoked"}
    if predicate == "org.member_of_candidate":
        return {"group": (j.get("target") or {}).get("parent"), "status": REVOKED_STATUS}
    return {"object_id": other[0] if other else None, "status": REVOKED_STATUS}


# ── 两家公司（M66 接进来）：同一家 / 不是 / 是子公司 ───────────────────
KIND_SAME_COMPANY = "same_company"
CONFIRMED_PARENT = "已确认母子"
CONFIRMED_CHILD = "已确认子公司"
SOURCE_ORDER = {"same_drug_bridge": 0, "same_record_ids": 1, "model": 2, "dict_alias": 3, "prefix": 4}  # 同药桥排最前
BRIDGE_FIRST = True  # 清单里同药桥的公司候选排在所有行最前；产品要改成只在公司候选里靠前，把它改 False


def org_apps(conn, org_ids: list[str]) -> dict[str, int]:
    """公司对象 -> 挂着它的受理号个数（每个受理号取最新一条 app.company_ref，值是公司对象号列表；M66 写）。没有这条说法就是空。"""
    rows = conn.execute(text(
        "SELECT e, count(*) FROM (SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims "
        "WHERE predicate = 'app.company_ref' ORDER BY subject_id, claim_id DESC) s, "
        "jsonb_array_elements_text(CASE WHEN jsonb_typeof(s.value) = 'array' THEN s.value ELSE '[]'::jsonb END) e "
        "WHERE e = ANY(:o) GROUP BY e"), {"o": org_ids}).all()
    return {r[0]: int(r[1]) for r in rows}


def _org_main(conn, org_id: str) -> str:
    """公司若已并到别的对象上（org.same_as 最新一条有主对象），顺着找到最后那个（最多 5 步）。"""
    seen = [org_id]
    for _ in range(MAX_CHAIN):
        row = _latest(conn, seen[-1], "org.same_as")
        nxt = (((row or {}).get("value") or {}).get("anchor") or {}).get("object_id")
        if nxt and nxt not in seen:
            seen.append(nxt)
        else:
            break
    return seen[-1]


def _group_of(conn, org_id: str) -> str | None:
    row = _latest(conn, org_id, "org.member_of")
    return ((row or {}).get("value") or {}).get("group")


def default_keep_org(conn, a: dict, b: dict) -> str:
    """默认留谁：中文名对象（org:cn_name）；都是或都不是，留试验加受理号多的；再一样留名字短的。人可以换。"""
    ids = [a["object_id"], b["object_id"]]
    t, ap = org_trials(conn, ids), org_apps(conn, ids)
    key = lambda o: (not o["object_id"].startswith("org:cn_name:"), -(len(t.get(o["object_id"], [])) + ap.get(o["object_id"], 0)),  # noqa: E731
                     len(o["name"] or o["id_value"]), o["object_id"])
    return sorted((a, b), key=key)[0]["object_id"]


def _cand_pair(conn, a: str, b: str, status: str, jid: int, by: str, at: str, note: str) -> None:
    for subj, other in ((a, b), (b, a)):
        _insert(conn, subj, "org.same_as_candidate", {"object_id": other, "status": status, "by": by, "at": at, "judgment_id": jid,
                                                      "evidence": note}, note)


def judge_same_company(conn, *, org_a: str, org_b: str, verdict: str, keep: str | None = None, parent: str | None = None,
                       note: str, by: str, expect_claim_id: int | None = None, **_) -> dict:
    note = _need_note(note, by)
    if verdict not in ("same", "different", "subsidiary"):
        raise JudgmentError("bad_verdict", "verdict 只能是 same、different 或 subsidiary")
    if org_a == org_b:
        raise JudgmentError("same_object", "两个编号是同一个对象")
    a, b = _object(conn, org_a, "org"), _object(conn, org_b, "org")
    pair = [org_a, org_b]
    restore = [{"subject": x, "predicate": "org.same_as_candidate", **_snap(_latest(conn, x, "org.same_as_candidate"), "model")} for x in pair]
    checks = [{"subject": x, "predicate": "org.same_as_candidate"} for x in pair]
    judged, other, target, effects, effect = org_a, org_b, {"verdict": verdict, "pair": pair}, {}, None
    if verdict == "same":
        keep = keep or default_keep_org(conn, a, b)
        if keep not in pair:
            raise JudgmentError("bad_keep", "keep 要是这两家之一")
        loser = org_b if keep == org_a else org_a
        main = _org_main(conn, keep)
        if main == _org_main(conn, loser):
            raise JudgmentError("already", "已经并在一起了")
        if main == loser:
            raise JudgmentError("cycle", "留下的那家已经并到另一家上了，会绕成圈；请反过来选")
        loser = _org_main(conn, loser)  # 被并的那家若已并到别的主对象上，挪的是它的主对象，旧的并法不动
        if _group_of(conn, loser) in (keep, main) or _group_of(conn, keep) in (loser, _org_main(conn, loser)):
            raise JudgmentError("parent_child", "这两家已记为母子，不能并成一家；先撤销母子再判")
        prev = _latest(conn, loser, "org.same_as")
        if expect_claim_id is not None and (prev["claim_id"] if prev else None) != expect_claim_id:
            raise JudgmentError("changed", "这家公司刚被别人改过，请刷新再看")
        judged, other = loser, keep
        target.update(keep=keep, main=main)
        restore.append({"subject": loser, "predicate": "org.same_as", **_snap(prev, "registry")})
        checks.append({"subject": loser, "predicate": "org.same_as"})
        effect = ("org.same_as", loser, {"anchor": {"type": "object", "object_id": main}, "evidence_kind": "reviewed", "evidence_ref": note, "by_rule": False})
    elif verdict == "subsidiary":
        if parent not in pair:
            raise JudgmentError("parent_required", "要写明哪一家是集团（parent）")
        child = org_b if parent == org_a else org_a
        group = _org_main(conn, parent)
        if _org_main(conn, child) == group:
            raise JudgmentError("already_same", "这两家已并成一家，不能再记母子；先撤销合并")
        prev = _latest(conn, child, "org.member_of")
        if ((prev or {}).get("value") or {}).get("group") == group:
            raise JudgmentError("already", "已经记过母子了")
        if _group_of(conn, group) == _org_main(conn, child):
            raise JudgmentError("cycle", "对方已记为你的子公司，会绕成圈")
        judged, other = child, parent
        target.update(parent=group, child=child)
        restore += [{"subject": child, "predicate": "org.member_of", **_snap(prev, "registry")},
                    {"subject": child, "predicate": "org.member_of_candidate", **_snap(_latest(conn, child, "org.member_of_candidate"), "model")}]
        checks += [{"subject": child, "predicate": "org.member_of"}, {"subject": child, "predicate": "org.member_of_candidate"}]
        effect = ("org.member_of", child, {"group": group, "evidence_kind": "reviewed", "evidence_ref": note})
    ids = [judged]
    t, ap = org_trials(conn, ids), org_apps(conn, ids)
    effects = {"trials": len(t.get(judged, [])), "applications": ap.get(judged, 0)}
    jv = {"kind": KIND_SAME_COMPANY, "action": {"same": "confirm", "different": "deny", "subsidiary": "confirm"}[verdict], "by": by,
          "at": _now(), "note": note, "object": judged, "other": other, "target": target, "restore": restore, "checks": checks,
          "effects": effects}
    jid = _insert(conn, judged, "human.judgment", jv, note)
    if effect:
        pred, subj, val = effect
        _insert(conn, subj, pred, {**val, "by": by, "at": jv["at"], "judgment_id": jid}, note)
    status = {"same": CONFIRMED_SAME, "different": CONFIRMED_DIFFERENT, "subsidiary": CONFIRMED_PARENT}[verdict]
    _cand_pair(conn, org_a, org_b, status, jid, by, jv["at"], note)
    if verdict == "subsidiary":
        _insert(conn, judged, "org.member_of_candidate", {"group": target["parent"], "status": CONFIRMED_CHILD, "by": by, "at": jv["at"],
                                                          "judgment_id": jid}, note)
    out = {"judgment_id": jid, "affected": {"applications_n": effects["applications"], "trials_n": effects["trials"], "scope": "org",
                                            "object_id": judged, "trials": t.get(judged, [])[:500]}}
    if verdict == "same":
        out["merged"] = {"from": judged, "into": target["main"]}
    if verdict == "subsidiary":
        out["member_of"] = {"child": judged, "parent": target["parent"]}
    return out


def _snap(row: dict | None, default_method: str) -> dict:
    return {"value": (row or {}).get("value"), "method": (row or {}).get("method") or default_method}


# 判断种类表：M66 的公司判断（同一家/不是/子公司）在这里加一项，写入、撤销、留痕、清单的外壳不变。
JUDGMENT_KINDS = {KIND_COUNTRY: judge_country, KIND_SAME_DRUG: judge_same_drug, KIND_SAME_COMPANY: judge_same_company}


def apply(kind: str, engine=None, **kw) -> dict:
    from db.session import get_engine

    fn = JUDGMENT_KINDS.get(kind)
    if fn is None:
        raise JudgmentError("bad_kind", "没有这种判断")
    with (engine or get_engine()).begin() as conn:
        _timeout(conn)
        return {"ok": True, **fn(conn, **kw)}


def do_revoke(engine=None, **kw) -> dict:
    from db.session import get_engine

    with (engine or get_engine()).begin() as conn:
        _timeout(conn)
        return {"ok": True, **revoke(conn, **kw)}


# ── 等人核清单 ────────────────────────────────────────────────────────
def pending(kind: str | None = None, limit: int = 2000, engine=None) -> dict:
    """三类待判断：模型判成中国但标了要复核且无复核结论的公司；最新一条 drug.possibly_same 仍是"待人核"的药对（两边只算一对）；
    最新一条 drug.name_check 是 unsure 且没被人复核过的药。每行带涉及的试验登记号（最多 200 个）和 trials 个数，
    排序在雷达侧（要加上本周信号和卡）；这里按试验数、名字稳定排。counts 是三类的全数，不受 limit 影响。"""
    from db.session import get_engine

    if kind and kind not in PENDING_KINDS:
        raise JudgmentError("bad_kind", "没有这一类")
    rows = []
    with (engine or get_engine()).connect() as conn:
        _timeout(conn)
        orgs = [dict(r) for r in conn.execute(text(
            "SELECT s.name_norm, s.name, s.country, s.country_method FROM atlas_sponsors s "
            "WHERE s.needs_review AND s.reviewed_at IS NULL ORDER BY s.name_norm")).mappings()]
        pairs = {}
        for r in conn.execute(text(
                "SELECT subject_id, value FROM (SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims "
                "WHERE predicate = 'drug.possibly_same' ORDER BY subject_id, claim_id DESC) t WHERE value->>'status' = :s"),
                {"s": PENDING_STATUS}):
            other = r[1].get("object_id")
            if other:
                pairs.setdefault(tuple(sorted((r[0], other))), r[1])
        unsure = [dict(r) for r in conn.execute(text(
            "SELECT n.subject_id, n.value->>'reason' AS reason, o.name FROM (SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims "
            "WHERE predicate = 'drug.name_check' ORDER BY subject_id, claim_id DESC) n JOIN atlas_objects o ON o.object_id = n.subject_id "
            "WHERE n.value->>'verdict' = 'unsure' AND NOT EXISTS (SELECT 1 FROM (SELECT DISTINCT ON (subject_id) method FROM atlas_claims "
            "WHERE predicate = 'drug.identity' AND subject_id = n.subject_id ORDER BY subject_id, claim_id DESC) i WHERE i.method = 'reviewed') "
            "ORDER BY n.subject_id")).mappings()]
        names = {r[0]: r[1] for r in conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:o)"),
                                                  {"o": sorted({x for p in pairs for x in p})})}
        ot = org_trials(conn, [f"org:registry_name:{o['name_norm']}" for o in orgs]) if kind in (None, "country") else {}
        dids = sorted({x for p in pairs for x in p} | {u["subject_id"] for u in unsure})
        dt = drug_trials(conn, dids) if kind != "country" else {}
    companies = _company_candidates(engine or get_engine()) if kind in (None, "same_company") else None
    counts = {"country": len(orgs), "same_drug": len(pairs), "not_drug_name": len(unsure),
              "same_company": len(companies) if companies is not None else _company_count(engine or get_engine())}
    counts["total"] = sum(counts.values())

    def row(k, oid, name, other, other_name, reason, ncts):
        return {"kind": k, "object": {"id": oid, "name": name}, "other": {"id": other, "name": other_name} if other else None,
                "reason": reason, "trials": len(ncts), "ncts": ncts[:200]}

    if kind in (None, "country"):
        for o in orgs:
            oid = f"org:registry_name:{o['name_norm']}"
            rows.append(row("country", oid, o["name"], None, None, f"模型判为{o['country']}，标了要复核", ot.get(oid, [])))
    if kind in (None, "same_drug"):
        for (x, y), v in sorted(pairs.items()):
            rows.append(row("same_drug", x, names.get(x, x), y, names.get(y, y), (v.get("evidence") or "可能是同一个，待人核"),
                            sorted(set(dt.get(x, [])) | set(dt.get(y, [])))))
    if kind in (None, "not_drug_name"):
        for u in unsure:
            rows.append(row("not_drug_name", u["subject_id"], u["name"], None, None, u["reason"] or "模型拿不准是不是药名", dt.get(u["subject_id"], [])))
    rows += companies or []
    rows.sort(key=lambda r: (-r["trials"], r["object"]["name"] or "", r["object"]["id"]))
    return {"counts": counts, "rows": rows[:limit]}


def _company_pairs(conn) -> dict:
    """待人核的公司候选对。M66 写两种说法：org.same_as_candidate（值 {object_id, status, source, score, reason, evidence}，是不是同一家）
    和 org.member_of_candidate（值 {group, status, source, reason, evidence}，是不是子公司）。每个对象取最新一条，状态是待人核的才算；
    同一对两边都写了，留来源靠前的那条。返回 {(对象, 对方, 关系): 值}，关系是 same 或 member_of（对象是子公司）。"""
    out = {}
    for pred, field, rel in (("org.same_as_candidate", "object_id", "same"), ("org.member_of_candidate", "group", "member_of")):
        for subj, v in conn.execute(text(
                "SELECT subject_id, value FROM (SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims WHERE predicate = :p "
                "ORDER BY subject_id, claim_id DESC) t WHERE value->>'status' = :s"), {"p": pred, "s": PENDING_STATUS}):
            other = v.get(field)
            if not other:
                continue
            key = (tuple(sorted((subj, other))), rel) if rel == "same" else ((subj, other), rel)
            old = out.get(key)
            if old is None or SOURCE_ORDER.get(v.get("source"), 9) < SOURCE_ORDER.get(old[2].get("source"), 9):
                out[key] = (subj, other, v)
    return out


def _company_count(engine) -> int:
    with engine.connect() as conn:
        _timeout(conn)
        return len(_company_pairs(conn))


def _company_candidates(engine) -> list[dict]:
    with engine.connect() as conn:
        _timeout(conn)
        pairs = list(_company_pairs(conn).items())
        ids = sorted({x for _, (a, b, _v) in pairs for x in (a, b)})
        names = {r[0]: r[1] for r in conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:o)"), {"o": ids})}
        ot, ap = org_trials(conn, ids), org_apps(conn, ids)
    rows = []
    for (_key, rel), (a, b, v) in pairs:
        ncts = sorted(set(ot.get(a, [])) | set(ot.get(b, [])))
        rows.append({"kind": "same_company", "relation": rel, "object": {"id": a, "name": names.get(a, a)},
                     "other": {"id": b, "name": names.get(b, b)}, "source": v.get("source") or "unknown", "score": v.get("score"),
                     "reason": v.get("reason") or ("可能是同一家" if rel == "same" else "可能是子公司"), "evidence": v.get("evidence") or "",
                     "trials": len(ncts), "ncts": ncts[:200], "applications": ap.get(a, 0) + ap.get(b, 0)})
    return rows


# ── 留痕 ──────────────────────────────────────────────────────────────
def trail(kind: str | None = None, by: str | None = None, since: str | None = None, cursor: int | None = None,
          limit: int = 50, engine=None) -> dict:
    from db.session import get_engine

    with (engine or get_engine()).connect() as conn:
        _timeout(conn)
        rows = conn.execute(text(
            "SELECT c.claim_id, c.created_at, c.value, o.name AS oname, p.name AS pname, "
            "(SELECT r.claim_id FROM atlas_claims r WHERE r.predicate='human.judgment' AND r.value->>'revokes' = c.claim_id::text LIMIT 1) AS revoked_by "
            "FROM atlas_claims c LEFT JOIN atlas_objects o ON o.object_id = c.value->>'object' "
            "LEFT JOIN atlas_objects p ON p.object_id = c.value->>'other' "
            "WHERE c.predicate = 'human.judgment' AND (CAST(:c AS bigint) IS NULL OR c.claim_id < :c) "
            "AND (CAST(:k AS text) IS NULL OR c.value->>'kind' = :k) AND (CAST(:b AS text) IS NULL OR c.value->>'by' = :b) "
            "AND (CAST(:s AS timestamptz) IS NULL OR c.created_at >= CAST(:s AS timestamptz)) ORDER BY c.claim_id DESC LIMIT :l"),
            {"c": cursor, "k": kind, "b": by, "s": since, "l": limit + 1}).mappings().all()
    out = []
    for r in rows[:limit]:
        v = r["value"]
        out.append({"judgment_id": r["claim_id"], "kind": v["kind"], "action": v["action"], "by": v["by"], "at": v["at"], "note": v["note"],
                    "object": {"id": v.get("object"), "name": r["oname"]},
                    "other": {"id": v.get("other"), "name": r["pname"]} if v.get("other") else None,
                    "target": v.get("target"), "before": v.get("before"), "after": v.get("after"), "revokes": v.get("revokes"),
                    "revoked_by": r["revoked_by"], "effects": v.get("effects") or {}})
    return {"rows": out, "next": out[-1]["judgment_id"] if len(rows) > limit and out else None}


def object_state(object_id: str, engine=None) -> dict:
    """某对象上现在有效的判断（最新一条没被撤销的 human.judgment），给对象页的"人复核"标记和"撤销"按钮用。"""
    from db.session import get_engine

    with (engine or get_engine()).connect() as conn:
        rows = conn.execute(text(
            "SELECT c.claim_id, c.value FROM atlas_claims c WHERE c.predicate='human.judgment' AND (c.subject_id = :o OR c.value->>'other' = :o) "
            "AND c.value->>'action' <> 'revoke' AND NOT EXISTS (SELECT 1 FROM atlas_claims r WHERE r.predicate='human.judgment' "
            "AND r.value->>'revokes' = c.claim_id::text) ORDER BY c.claim_id DESC LIMIT 20"), {"o": object_id}).all()
        out = []
        for cid, v in rows:
            if _effect_is_latest(conn, v, cid):
                out.append({"judgment_id": cid, "kind": v["kind"], "action": v["action"], "by": v["by"], "at": v["at"], "note": v["note"],
                            "target": v.get("target")})
    return {"object_id": object_id, "active": out}
