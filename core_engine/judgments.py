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
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import text

from core_engine import fda_company
from core_engine import companies as co  # M66：公司对象、同一家/不是/子公司的判断、公司候选的读法

SQL_TIMEOUT = "30s"
KIND_COUNTRY, KIND_SAME_DRUG, KIND_SAME_COMPANY, KIND_LINK_DRUG = "country", "same_drug", co.KIND_SAME_COMPANY, "link_drug"
KIND_NAME_CHECK = "name_check"  # M69 第二段 R7：是不是药名（写 drug.name_check）
NAME_VERDICTS = ("drug_name", "not_drug_name")
TEACHER_BATCH_FILE = Path(__file__).resolve().parents[1] / "config" / "m69_teacher_batch.json"  # 只给老师判的 36 条（M69 第二段 Q1）
PENDING_KINDS = ("country", "same_drug", "not_drug_name", "same_company", "drug_link")
PENDING_STATUS = "待人核"
COUNTRY_ZH = {"CN": "中国", "HK": "中国香港", "MO": "中国澳门", "TW": "中国台湾", "US": "美国", "unknown": "国别不明", "JP": "日本", "KR": "韩国", "GB": "英国", "DE": "德国"}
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
    if predicate == "human.judgment" and co.JUDGMENT_EXTRA.get():  # 学生提交、老师通过：留痕里多记 submitted_by、submission_id
        value = {**value, **co.JUDGMENT_EXTRA.get()}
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
        "SELECT name_norm, country, country_method, needs_review, reviewed_country, reviewed_evidence, reviewed_at, review_kind "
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
                            if k in ("needs_review", "reviewed_country", "reviewed_evidence", "reviewed_at", "review_kind")} if sp else None)}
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
        conn.execute(text("UPDATE atlas_sponsors SET reviewed_country=:c, reviewed_evidence=:e, reviewed_at=NOW(), review_kind='human', needs_review=FALSE "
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


# ── 认药：人定一个转人工/被驳回/骨架节点候选的药认到哪里 ────────────────────
def spelling_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def spelling_followers(conn, drug: str, parsed: dict) -> list[dict]:
    """同一个写法（去掉大小写、空格、标点后完全相同）、现在还在等人核（转人工、驳回、新药、没有认药结果）的其他药对象：人确认一个写法，它们跟着连。"""
    name = conn.execute(text("SELECT name FROM atlas_objects WHERE object_id=:o"), {"o": drug}).scalar()
    key = spelling_key(name)
    if len(key) < 3:
        return []
    rows = conn.execute(text(
        "SELECT o.object_id, i.value, i.method FROM atlas_objects o LEFT JOIN LATERAL (SELECT value, method FROM atlas_claims c WHERE c.subject_id = o.object_id "
        "AND c.predicate = 'drug.identity' ORDER BY c.claim_id DESC LIMIT 1) i ON TRUE WHERE o.kind = 'drug' AND o.object_id <> :d "
        "AND regexp_replace(lower(o.name), '[^a-z0-9]', '', 'g') = :k LIMIT 2000"), {"d": drug, "k": key}).mappings().all()
    own = parsed.get("object_id")
    out = []
    for r in rows:
        v = r["value"] or {}
        if r["object_id"] == own or r["method"] == "reviewed" or v.get("status") not in (None, "human", "rejected_by_check", "new"):
            continue
        out.append({"object_id": r["object_id"], "value": r["value"], "method": r["method"]})
    return out


def judge_link_drug(conn, *, drug: str, anchor: str, note: str, by: str, expect_claim_id: int | None = None, follow: bool = True, **_) -> dict:
    """anchor 写法同 drug_identity review：skeleton:节点编号 / ncit:编号 / chembl:编号 / object:对象编号 / new（认成新药）。
    写 drug.identity（来路 reviewed，step=review，带 judgment_id），留痕 human.judgment；撤销时把原来那条原样再追加一遍。"""
    from core_engine.drug_identity import parse_anchor

    note = _need_note(note, by)
    obj = _object(conn, drug, "drug")
    try:
        parsed = parse_anchor(anchor)
    except ValueError as exc:
        raise JudgmentError("bad_anchor", str(exc)) from None
    if parsed.get("type") == "object":
        if parsed["object_id"] == drug:
            raise JudgmentError("self", "不能认到自己")
        _object(conn, parsed["object_id"], "drug")
    prev = _latest(conn, drug, "drug.identity")
    if expect_claim_id is not None and (prev["claim_id"] if prev else None) != expect_claim_id:
        raise JudgmentError("changed", "这个药刚被别人改过，请刷新再看")
    if prev and prev["method"] == "reviewed" and (prev["value"] or {}).get("step") == "review":
        raise JudgmentError("already", "这个药已经有人判过了；要改先撤销")
    trials = drug_trials(conn, [drug]).get(drug, [])
    followers = spelling_followers(conn, drug, parsed) if follow else []
    restore = [{"subject": drug, "predicate": "drug.identity", "value": (prev or {}).get("value"), "method": (prev or {}).get("method") or "registry"}]
    restore += [{"subject": f["object_id"], "predicate": "drug.identity", "value": f["value"], "method": f["method"] or "registry"} for f in followers]
    jv = {"kind": KIND_LINK_DRUG, "action": "confirm", "by": by, "at": _now(), "note": note, "object": drug, "other": None,
          "target": {"anchor": anchor, "followed": [f["object_id"] for f in followers]}, "restore": restore,
          "effects": {"trials": len(trials), "followed": len(followers)}}
    jid = _insert(conn, drug, "human.judgment", jv, note)
    ident = {"anchor": parsed, "status": "new" if parsed["type"] == "new" else "matched", "step": "review", "reason": f"人工复核（{by}）：{note}",
             "matched_name": obj["name"], "candidates": [], "checks": {"tumor_class": "na", "form": "na"}, "judgment_id": jid, "by": by, "at": jv["at"]}
    _insert(conn, drug, "drug.identity", ident, note)
    for f in followers:
        _insert(conn, f["object_id"], "drug.identity", {**ident, "step": "review_follow", "reason": f"人工复核（{by}）：同写法跟着连：{note}", "follows": drug}, note)
    return {"judgment_id": jid, "followed": len(followers),
            "affected": {"trials_n": len(trials), "scope": "drug", "object_id": drug, "trials": trials[:500]}}


# ── 是不是药名（M69 第二段 R7）：人判"是药名 / 不是药名"，写 drug.name_check ─────────────
def _name_followers(conn, drug: str, verdict: str) -> list[dict]:
    """同一个写法（spelling_key 相同）、最新一条 drug.name_check 还不是人判、也不已经是这个结论的其他药对象：跟着判。"""
    name = conn.execute(text("SELECT name FROM atlas_objects WHERE object_id=:o"), {"o": drug}).scalar()
    key = spelling_key(name)
    if len(key) < 3:
        return []
    rows = conn.execute(text(
        "SELECT o.object_id, n.value, n.method FROM atlas_objects o LEFT JOIN LATERAL (SELECT value, method FROM atlas_claims c WHERE c.subject_id = o.object_id "
        "AND c.predicate = 'drug.name_check' ORDER BY c.claim_id DESC LIMIT 1) n ON TRUE WHERE o.kind = 'drug' AND o.object_id <> :d "
        "AND regexp_replace(lower(o.name), '[^a-z0-9]', '', 'g') = :k LIMIT 2000"), {"d": drug, "k": key}).mappings().all()
    return [{"object_id": r["object_id"], "value": r["value"], "method": r["method"]} for r in rows
            if r["method"] != "reviewed" and (r["value"] or {}).get("verdict") != verdict]


def judge_name_check(conn, *, drug: str, verdict: str, note: str, by: str, expect_claim_id: int | None = None, follow: bool = True, **_) -> dict:
    """verdict：drug_name（是药名）/ not_drug_name（不是药名）。写 drug.name_check（来路 reviewed，by=human，带 judgment_id），同写法的跟着判；
    留痕 human.judgment(kind=name_check)，restore 里是每个对象被盖掉的那条，撤销时原样再追加。不是药名的不再算进药数（inventory 读最新一条）；
    是药名的离开"拿不准"清单，认药状态还是 new 的进认药清单（pending）。"""
    note = _need_note(note, by)
    if verdict not in NAME_VERDICTS:
        raise JudgmentError("bad_verdict", "verdict 只能是 drug_name 或 not_drug_name")
    _object(conn, drug, "drug")
    prev = _latest(conn, drug, "drug.name_check")
    if expect_claim_id is not None and (prev["claim_id"] if prev else None) != expect_claim_id:
        raise JudgmentError("changed", "这个写法刚被别人判过，请刷新再看")
    if prev and prev["method"] == "reviewed" and (prev["value"] or {}).get("by") == "human":
        raise JudgmentError("already", "这个写法是不是药名已经有人判过了；要改先撤销")
    followers = _name_followers(conn, drug, verdict) if follow else []
    subjects = [drug] + [f["object_id"] for f in followers]
    restore = [{"subject": drug, "predicate": "drug.name_check", "value": (prev or {}).get("value"), "method": (prev or {}).get("method") or "registry"}]
    restore += [{"subject": f["object_id"], "predicate": "drug.name_check", "value": f["value"], "method": f["method"] or "registry"} for f in followers]
    dt = drug_trials(conn, subjects)
    trials = sorted({n for s in subjects for n in dt.get(s, [])})
    jv = {"kind": KIND_NAME_CHECK, "action": "confirm", "by": by, "at": _now(), "note": note, "object": drug, "other": None,
          "target": {"verdict": verdict, "followed": subjects[1:]}, "restore": restore,
          "effects": {"trials": len(trials), "followed": len(followers), "not_drug": verdict == "not_drug_name"}}
    jid = _insert(conn, drug, "human.judgment", jv, note)
    for s in subjects:
        _insert(conn, s, "drug.name_check", {"verdict": verdict, "by": "human", "reviewer": by, "at": jv["at"], "judgment_id": jid,
                                             "reason": f"人工判断（{by}）：{note}" + ("" if s == drug else "（同写法跟着判）")}, note)
    return {"judgment_id": jid, "followed": len(followers), "verdict": verdict,
            "affected": {"trials_n": len(trials), "scope": "drug", "object_id": drug, "trials": trials[:500]}}


# ── 只给老师判的 36 条（M69 第二段 Q1）─────────────────────────────────
def teacher_batch(path: Path | None = None) -> dict:
    """{subclass, items:[{object_id, name, why, expect_anchor}]}；文件没有就是空。名单 12-02 只读取数后固定在 config 里。"""
    p = Path(path or TEACHER_BATCH_FILE)
    if not p.exists():
        return {"subclass": None, "items": []}
    return json.loads(p.read_text(encoding="utf-8"))


# ── 撤销 ──────────────────────────────────────────────────────────────
def _effect_is_latest(conn, j: dict, jid: int) -> bool:
    """这条判断的效力说法现在还是各自谓词上最新一条（没被后来的判断盖掉），才许撤。"""
    if j["kind"] == KIND_SAME_COMPANY:
        return co.effect_is_latest(conn, j, jid)
    checks = []
    if j["kind"] == KIND_COUNTRY:
        checks.append((j["object"], "org.country"))
    elif j["kind"] == KIND_LINK_DRUG:
        checks.append((j["object"], "drug.identity"))
    elif j["kind"] == KIND_NAME_CHECK:
        checks.append((j["object"], "drug.name_check"))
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
            conn.execute(text("UPDATE atlas_sponsors SET reviewed_country=:c, reviewed_evidence=:e, reviewed_at=CAST(:t AS timestamptz), needs_review=:n, review_kind=:rk "
                              "WHERE name_norm=:k"),
                         {"c": sp["reviewed_country"], "e": sp["reviewed_evidence"], "t": sp["reviewed_at"], "n": sp["needs_review"], "rk": sp.get("review_kind"),
                          "k": j["object"].split(":", 2)[2]})
        restored.append({"predicate": "org.country"})
    else:
        if j["kind"] == KIND_SAME_COMPANY:
            restored += co.restore_same_company(conn, j, rid, note)
        for r in ([] if j["kind"] == KIND_SAME_COMPANY else j["restore"]):
            v = r["value"] or _blank(r["predicate"], r["subject"], j)
            _insert(conn, r["subject"], r["predicate"], {**v, "restored_by": rid}, note, method=r["method"])
            restored.append({"predicate": r["predicate"], "subject": r["subject"]})
    effects = dict(j.get("effects") or {})
    if j["kind"] == KIND_LINK_DRUG:  # 通过以后新来的同写法对象自动连上了（step=review_inherit）：一起回到程序自己的结果（M69 第二段 B）
        from core_engine import drug_identity as di

        back = di.revert_inherited(conn, judgment_id, rid)
        restored += [{"predicate": "drug.identity", "subject": s, "inherited": True} for s in back]
        effects["inherited_reverted"] = len(back)
    out = {"judgment_id": rid, "revokes": judgment_id, "restored": restored, "effects": effects,
           "affected": {"scope": "drug" if j["kind"] in (KIND_SAME_DRUG, KIND_LINK_DRUG, KIND_NAME_CHECK) else "org", "object_id": j["object"],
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
    if predicate == "drug.name_check":  # 原来没有名字过筛结论：回到"拿不准"，重新进清单
        return {"verdict": "unsure", "by": "revoked", "reason": "人工判断已撤销，回到拿不准"}
    if predicate == "drug.possibly_same":
        return {"object_id": other[0] if other else None, "status": REVOKED_STATUS}
    return {"object_id": other[0] if other else None, "status": REVOKED_STATUS}
    if predicate == "org.same_as":
        return {"anchor": None, "evidence_kind": "revoked"}
    if predicate == "org.member_of":
        return {"group": None, "evidence_kind": "revoked"}
    if predicate == "org.member_of_candidate":
        return {"group": (j.get("target") or {}).get("parent"), "status": REVOKED_STATUS}
    return {"object_id": other[0] if other else None, "status": REVOKED_STATUS}


# 判断种类表：M66 的公司判断（同一家/不是/子公司）在这里加一项，写入、撤销、留痕、清单的外壳不变。
JUDGMENT_KINDS = {KIND_COUNTRY: judge_country, KIND_SAME_DRUG: judge_same_drug, KIND_SAME_COMPANY: co.judge_same_company,
                  KIND_LINK_DRUG: judge_link_drug, KIND_NAME_CHECK: judge_name_check}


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


# ── 认药人核清单：按写法去重、按用处排序 ─────────────────────────────────────
TIER_LABEL = {0: "撤过头的带剂量真药", 1: "现有卡和命中里的药", 2: "中国申办方三期试验里的药", 3: "监管名单里的药", 4: "其余"}
CARD_DRUGS_FILE = "/data/atlas-audit/card_drugs.txt"  # 雷达那边现有卡和命中里的药对象编号，一行一个（雷达导出放在这里；没有这个文件，第 1 档是 0）
DOSE_RATIO_RE = re.compile(r"\d+(?:[.,]\d+)?\s*(?:mg|g|mcg|ug|µg|ml|iu|%|u)\s*/\s*(?:kg|day|d|ml|m2|h|hr|l|dl|week|wk|dose)(?![a-z])", re.IGNORECASE)


# 这个药对象最新一条 drug.name_check 若是人判的，取它的结论（drug_name / not_drug_name），否则空（认药清单的 SQL 里用，i 是认药那一行）
HUMAN_NAME_CHECK = ("SELECT CASE WHEN n.value->>'by' = 'human' THEN n.value->>'verdict' END FROM atlas_claims n "
                    "WHERE n.subject_id = i.subject_id AND n.predicate = 'drug.name_check' ORDER BY n.claim_id DESC LIMIT 1")


def drug_priority(conn, drug_ids: list[str], dt: dict) -> dict[str, int]:
    """每个药对象的用处档（越小越靠前）：1 现有卡和命中里的药（读 CARD_DRUGS_FILE）；2 中国申办方（普查盘）三期试验里的药；3 监管名单里的药；4 其余。"""
    import os

    cards = set()
    if os.path.exists(CARD_DRUGS_FILE):
        cards = {x.strip() for x in open(CARD_DRUGS_FILE, encoding="utf-8") if x.strip()}
    p3 = set()
    if conn.execute(text("SELECT to_regclass('atlas_census_members') IS NOT NULL")).scalar():
        p3 = {r[0] for r in conn.execute(text(
            "SELECT nct FROM atlas_census_members WHERE pull_id = (SELECT max(pull_id) FROM atlas_census_pulls WHERE ok) AND phases ? 'PHASE3'"))}
    reg = {r[0] for r in conn.execute(text(  # 每个（名单条目、药）最新一条；M61 按批次撤回了的（revoked）不算
        "SELECT o FROM (SELECT DISTINCT ON (subject_id, value->>'object_id') value->>'object_id' AS o, value ? 'revoked' AS gone FROM atlas_claims "
        "WHERE predicate = 'reg.drug' AND value->>'object_id' IS NOT NULL ORDER BY subject_id, value->>'object_id', claim_id DESC) t WHERE NOT gone"))}
    out = {}
    for d in drug_ids:
        out[d] = 1 if d in cards else 2 if p3 & set(dt.get(d, [])) else 3 if d in reg else 4
    return out


def link_groups(links: list[dict], dt: dict, prio: dict) -> list[dict]:
    """转人工、驳回、候选的药对象按写法去重成一个个写法：每个写法一行，带这个写法下几个药对象、用处档、候选写法（去掉剂量后的样子）。"""
    groups: dict[str, dict] = {}
    for x in links:
        key = spelling_key(x["name"]) or x["subject_id"]
        over = x.get("step") == "gate" and (x.get("gate_reason") or "").startswith("复方") and bool(DOSE_RATIO_RE.search(x["name"] or ""))
        why = ("检查没过，驳回自动认：" if x["status"] == "rejected_by_check" else "转人工：") + (x["reason"] or "")
        if x["status"] == "new":  # M69 第二段：人判了"是药名"，程序没认到哪个药
            why = "人工判断是药名，还没认到哪个药：" + (x["reason"] or "")
        if x["merge_cand"]:
            why = "底图上几个节点可能是同一个药，只出候选：" + (x["reason"] or "")
        if over:
            why = "带剂量的写法，被当成复方撤过头了；去掉剂量后的写法见候选：" + (x["reason"] or "")
        g = groups.get(key)
        tier = 0 if over else prio.get(x["subject_id"], 4)
        if g is None:
            groups[key] = {"object_id": x["subject_id"], "name": x["name"], "spelling": key, "reason": why, "objects_n": 1, "tier": tier,
                           "ncts": sorted(set(dt.get(x["subject_id"], []))), "over_revoked": over, "subclass": x.get("subclass"),
                           "candidate_name": name_gate_dose_stripped(x["name"])}
        else:
            g["objects_n"] += 1
            g["ncts"] = sorted(set(g["ncts"]) | set(dt.get(x["subject_id"], [])))
            g["over_revoked"] = g["over_revoked"] or over
            if tier < g["tier"]:
                g["tier"], g["reason"] = tier, why
            if x["subject_id"] < g["object_id"]:  # 代表对象固定取编号最小的（M69：分条键要稳）
                g["object_id"], g["name"] = x["subject_id"], x["name"]
    return list(groups.values())


def name_gate_dose_stripped(name: str) -> str:
    from disambiguation import name_gate

    return name_gate.dose_stripped(name)


# ── 等人核清单 ────────────────────────────────────────────────────────

def _note(text, name):
    """The program's note on a list card in plain words, as the teacher's panel shows it (drug_panels.program_note)."""
    from core_engine.drug_panels import program_note  # 晚导入：drug_panels 读 evidence，避免循环

    return program_note(text, name) if text else text

STUDENT_KINDS = ("country", "same_drug", "drug_link", "not_drug_name")  # 学生能判的四种（同一家公司学生还判不了）
STUDENT_LAST_TIER = 3  # 认药清单学生只拿前四档（带剂量真药、卡和命中里的药、中国申办方三期、监管名单），第 4 档等小类抽检
AUDIENCES = ("student", "teacher_only")


def for_audience(rows: list[dict], audience: str | None) -> list[dict]:
    """按"给谁"筛（T1-03：在 atlas 这边筛好再给，不让雷达先截前 N 行再筛）。
    student：能交给学生的——四种题；认药只要前四档、不要只给老师的。teacher_only：只给老师判的认药写法（不论哪一档）。空：全部。"""
    if not audience:
        return rows
    if audience == "student":
        return [r for r in rows if r["kind"] in STUDENT_KINDS and not r.get("teacher_only")
                and (r["kind"] != "drug_link" or r.get("tier", 0) <= STUDENT_LAST_TIER)]
    if audience == "teacher_only":
        return [r for r in rows if r.get("teacher_only")]
    raise JudgmentError("bad_audience", "没有这种给谁")


# ── 优先级分档和对得平的计数（第二阶段，12-03）──────────────────────────────
# 每条待判一个分档：student_ready 能交给学生的；teacher_only 只给老师判的（研发代号那批）；teacher_ready 学生判不了、老师判的（同一家公司）；
# held_tier4 认药第 4 档，暂不发。可判＝前三档之和。两条等式：总数＝可判＋不发给学生的；各类可判数之和＝可判数。
BUCKETS = ("student_ready", "teacher_only", "teacher_ready", "held_tier4")
ACTIONABLE = ("student_ready", "teacher_only", "teacher_ready")
BUCKET_LABEL = {"student_ready": "可判：交给学生", "teacher_only": "可判：只给老师（研发代号）", "teacher_ready": "可判：老师判（学生判不了）",
                "held_tier4": "不发给学生：认药第 4 档，暂存"}


def bucket_of(r: dict) -> str:
    """一条待判在哪一档（和 for_audience 的 student 同一口径）。纯函数。"""
    if r.get("teacher_only"):
        return "teacher_only"
    if r["kind"] == "drug_link" and r.get("tier", 0) > STUDENT_LAST_TIER:
        return "held_tier4"
    return "student_ready" if r["kind"] in STUDENT_KINDS else "teacher_ready"


def tally(rows: list[dict]) -> dict:
    """对得平的计数（纯函数）：总数、可判、不发给学生的，各档、各类可判数、认药各档怎么分，43 家标几条；两条等式算好一起给。"""
    by_bucket = Counter(r["bucket"] for r in rows)
    actionable = sum(by_bucket[b] for b in ACTIONABLE)
    held = by_bucket["held_tier4"]
    kinds = {k: sum(1 for r in rows if r["kind"] == k and r["bucket"] in ACTIONABLE) for k in PENDING_KINDS}
    tiers = {}
    for r in rows:
        if r["kind"] == "drug_link":
            t = tiers.setdefault(str(r.get("tier", 0)), {"label": TIER_LABEL.get(r.get("tier", 0), ""), "student_ready": 0, "teacher_only": 0, "held_tier4": 0})
            t[r["bucket"]] = t.get(r["bucket"], 0) + 1
    k43 = Counter(t["level"] for r in rows for t in r.get("priority_tags") or [] if t.get("tag") == "key43")
    total = len(rows)
    return {
        "total": total, "actionable": actionable, "held": held,
        "by_bucket": {b: by_bucket[b] for b in BUCKETS}, "bucket_labels": BUCKET_LABEL,
        "actionable_by_kind": kinds, "drug_link_tiers": dict(sorted(tiers.items())),
        "key43": {"事实": k43["事实"], "候选": k43["候选"]},
        "equations": {
            "total": {"text": f"总数 {total} ＝ 可判 {actionable} ＋ 不发给学生的 {held}", "ok": total == actionable + held},
            "kinds": {"text": "各类可判 " + " ＋ ".join(str(kinds[k]) for k in PENDING_KINDS) + f" ＝ 可判 {actionable}",
                      "ok": sum(kinds.values()) == actionable, "order": list(PENDING_KINDS)},
        },
    }


def filter_rows(rows: list[dict], bucket: str | None = None, tier: int | None = None) -> list[dict]:
    """按档（含 key43：带 43 家标的）、按认药档筛。纯函数。"""
    if bucket == "key43":
        rows = [r for r in rows if any(t.get("tag") == "key43" for t in r.get("priority_tags") or [])]
    elif bucket:
        if bucket not in BUCKETS:
            raise JudgmentError("bad_bucket", "没有这一档")
        rows = [r for r in rows if r["bucket"] == bucket]
    if tier is not None:
        rows = [r for r in rows if r["kind"] == "drug_link" and r.get("tier", 0) == tier]
    return rows


def cut(rows: list, offset: int = 0, limit: int | None = None) -> tuple[list, dict]:
    """真要截断时说清楚还有多少没给：total 是筛完的全数，remaining 是这一页之后还剩几行，next_offset 是下一页从哪开始（没有了就是空）。"""
    page = rows[offset:offset + limit] if limit else rows[offset:]
    remaining = max(len(rows) - offset - len(page), 0)
    return page, {"total": len(rows), "offset": offset, "returned": len(page), "remaining": remaining,
                  "next_offset": offset + len(page) if remaining else None}


def pending(kind: str | None = None, limit: int | None = None, engine=None, audience: str | None = None, offset: int = 0,
            bucket: str | None = None, tier: int | None = None) -> dict:
    """三类待判断：模型判成中国但标了要复核且无复核结论的公司；最新一条 drug.possibly_same 仍是"待人核"的药对（两边只算一对）；
    最新一条 drug.name_check 是 unsure 且没被人复核过的药。每行带涉及的试验登记号（最多 200 个）和 trials 个数，
    排序在雷达侧（要加上本周信号和卡）；这里按试验数、名字稳定排。counts 是各类的全数，不受 audience、limit 影响。
    audience（给谁）先筛，再按 offset、limit 取一页；不给 limit 就是筛完的整张。回里 total、remaining 说清楚还有多少没给。"""
    from db.session import get_engine

    if kind and kind not in PENDING_KINDS:
        raise JudgmentError("bad_kind", "没有这一类")
    if audience and audience not in AUDIENCES:
        raise JudgmentError("bad_audience", "没有这种给谁")
    rows = []
    with (engine or get_engine()).connect() as conn:
        _timeout(conn)
        orgs = [dict(r) for r in conn.execute(text(
            "SELECT s.name_norm, s.name, s.country, s.country_method, s.known_trials, s.review_kind, s.reviewed_country, s.reviewed_evidence "
            "FROM atlas_sponsors s WHERE (s.needs_review AND s.reviewed_at IS NULL) OR s.review_kind IN ('web_search', 'model') ORDER BY s.name_norm")).mappings()]
        fda = fda_company.pending_rows(conn)  # 美国药监局信函和召回里、模型判为中国的公司（申办方表外）：排最前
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
        links = [dict(r) for r in conn.execute(text(
            "SELECT i.subject_id, i.value->>'status' AS status, i.value->>'reason' AS reason, o.name, i.value->'candidates' AS cands, "
            "i.value->>'step' AS step, i.value->'gate'->>'reason' AS gate_reason, i.value->>'subclass' AS subclass, "
            "(i.value ? 'merge_candidate') AS merge_cand FROM (SELECT DISTINCT ON (subject_id) subject_id, value, method FROM atlas_claims "
            "WHERE predicate = 'drug.identity' ORDER BY subject_id, claim_id DESC) i JOIN atlas_objects o ON o.object_id = i.subject_id "
            "WHERE i.method <> 'reviewed' AND (i.value->>'status' IN ('human', 'rejected_by_check') OR (i.value->>'status' = 'new' AND "
            f"({HUMAN_NAME_CHECK}) = 'drug_name')) AND COALESCE(({HUMAN_NAME_CHECK}), '') <> 'not_drug_name' "
            "ORDER BY i.subject_id")).mappings()]  # M69 第二段：人判"是药名"、还没认的进认药清单；人判"不是药名"的出清单
        names = {r[0]: r[1] for r in conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:o)"),
                                                  {"o": sorted({x for p in pairs for x in p})})}
        ot = org_trials(conn, [f"org:registry_name:{o['name_norm']}" for o in orgs]) if kind in (None, "country") else {}
        dids = sorted({x for p in pairs for x in p} | {u["subject_id"] for u in unsure} | {x["subject_id"] for x in links})
        dt = drug_trials(conn, dids) if kind != "country" else {}
        prio = drug_priority(conn, [x["subject_id"] for x in links], dt) if links else {}
    with (engine or get_engine()).connect() as conn:
        _timeout(conn)
        companies = co.pending_rows(conn)  # 每一对最新一条、同药桥最前（M66）
    groups = link_groups(links, dt, prio)
    counts = {"country": len(orgs) + len(fda), "same_drug": len(pairs), "not_drug_name": len(unsure), "same_company": companies["count"],
              "drug_link": len(groups)}
    counts["total"] = sum(counts.values())

    def row(k, oid, name, other, other_name, reason, ncts):
        return {"kind": k, "object": {"id": oid, "name": name}, "other": {"id": other, "name": other_name} if other else None,
                "reason": reason, "trials": len(ncts), "ncts": ncts[:200]}

    if kind in (None, "country"):
        for o in orgs:
            oid = f"org:registry_name:{o['name_norm']}"
            if o["review_kind"] == "web_search":  # M68：网上查的只是候选，出处带上，等人核；生效国别仍取 reviewed_country
                why = f"网上查的、待人核：{COUNTRY_ZH.get(o['reviewed_country'], o['reviewed_country'])}（出处：{o['reviewed_evidence'] or '无'}）"
            elif o["review_kind"] == "model":  # 没有网址出处、凭已知灌进去的：按模型判定，也等人核
                why = f"模型判定、待人核：{COUNTRY_ZH.get(o['reviewed_country'], o['reviewed_country'])}（无网址出处）"
            else:
                why = "模型判不出国别，标了要复核" if o["country"] == "unknown" else f"模型判为{COUNTRY_ZH.get(o['country'], o['country'])}，标了要复核"
            r = row("country", oid, o["name"], None, None, why, ot.get(oid, []))
            r["trials"] = max(r["trials"], o["known_trials"] or 0)  # 普查盘里登记的试验数（试验对象还没入库的公司也有数）
            rows.append(r)
    if kind in (None, "country"):
        rows += fda
    if kind in (None, "same_drug"):
        for (x, y), v in sorted(pairs.items()):
            r = row("same_drug", x, names.get(x, x), y, names.get(y, y), (v.get("evidence") or "可能是同一个，待人核"),
                    sorted(set(dt.get(x, [])) | set(dt.get(y, []))))
            r["program_pick"] = "possibly_same"  # 审核页改版：程序初判（选完才给人看，由雷达管）
            rows.append(r)
    if kind in (None, "not_drug_name"):
        for u in unsure:
            rows.append(row("not_drug_name", u["subject_id"], u["name"], None, None, _note(u["reason"], u["name"]) or "模型拿不准是不是药名", dt.get(u["subject_id"], [])))
    link_rows = []
    batch = teacher_batch()
    only_teacher = {x["object_id"]: x for x in batch.get("items", [])}
    if kind in (None, "drug_link"):
        for g in groups:
            r = row("drug_link", g["object_id"], g["name"], None, None, (_note(g["reason"], g["name"]) or "")[:300], g["ncts"])
            r.update({"tier": g["tier"], "tier_label": TIER_LABEL[g["tier"]], "spelling": g["spelling"], "objects_n": g["objects_n"],
                      "follow_n": g["objects_n"] - 1, "follow_text": f"确认后，同写法的另外 {g['objects_n'] - 1} 个药对象跟着连" if g["objects_n"] > 1 else "只有这一个写法",
                      "candidate_name": g["candidate_name"], "over_revoked": g["over_revoked"], "subclass": g["subclass"]})
            if g["object_id"] in only_teacher:  # M69 第二段 Q1：只分给老师账号（雷达管分给谁）
                r.update({"teacher_only": True, "teacher_batch": batch.get("subclass")})
            link_rows.append(r)
    if kind in (None, "same_company"):
        rows += companies["rows"]
    rows.sort(key=lambda r: (not r.get("first"), -r["trials"], r["object"]["name"] or "", r["object"]["id"]))
    # 只给老师的排最前（12-02 补法，留着：要截断时它们也不会被截到后面）
    link_rows.sort(key=lambda r: (not r.get("teacher_only"), r["tier"], -r["trials"], r["object"]["name"] or ""))
    rows += link_rows
    from core_engine import key43  # 43 家重点企业的标（名单读不到就不打标）

    k43 = key43.load()
    with (engine or get_engine()).connect() as conn:
        _timeout(conn)
        drugs43 = key43.drug_hits(conn, k43) if k43 and any(r["kind"] != "country" for r in rows) else {}
    key43.tag_rows(rows, drugs43, k43)
    for r in rows:
        r["bucket"] = bucket_of(r)
    whole = tally(rows)  # 筛给谁、筛档之前的整池：老师页、管理页的总数不随筛选归零
    rows = filter_rows(for_audience(rows, audience), bucket, tier)
    page, more = cut(rows, offset, limit)
    tiers = Counter(g["tier"] for g in groups)
    return {"counts": counts, "rows": page, "audience": audience, **more, "audience_counts": dict(Counter(r["kind"] for r in rows)),
            "drug_link_objects": len(links), "drug_link_tiers": {TIER_LABEL[t]: tiers[t] for t in sorted(TIER_LABEL)}, "tally": whole,
            "key43_loaded": len(k43)}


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
                    "revoked_by": r["revoked_by"], "effects": v.get("effects") or {},
                    "submitted_by": v.get("submitted_by"), "submitted_at": v.get("submitted_at"), "decided_by": v["by"], "decided_at": v["at"]})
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
                            "target": v.get("target"), "submitted_by": v.get("submitted_by"), "submitted_at": v.get("submitted_at"),
                            "decided_by": v["by"], "decided_at": v["at"]})
    return {"object_id": object_id, "active": out}
