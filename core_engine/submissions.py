"""公网审核：学生提交的判断（先待老师过，通过才生效）和"两个写法是不是同一个"的标注。
提交表、标注表见 migration/versions/V066。提交本身不写任何说法；通过时在同一事务里调 judgments 的写函数（和直接判同一条路），
human.judgment 的值多记 submitted_by、submission_id，by 是通过的老师。标注只追加，不碰对象和说法。
账号一律是 public_id，这里不存人名。接口见 api/routers/judgment_review.py。
"""
import csv
import hashlib
import json
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from core_engine import companies as co
from core_engine import judgments

SQL_TIMEOUT = "30s"
KINDS = ("country", "same_drug", "same_company")
KNOWN_CSV = Path("/data/dumps-zk/zk_legacy-entity_merge_log-人工-M68第一批标准答案-20261202.csv")
CONFLICT_CODES = ("changed", "not_latest", "already", "already_revoked", "cycle", "parent_child", "same_group")


class ReviewError(Exception):
    """可以直接回给人看的错误；status 是 HTTP 状态。"""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _engine(engine):
    if engine is not None:
        return engine
    from db.session import get_engine

    return get_engine()


def _timeout(conn):
    conn.execute(text(f"SET LOCAL statement_timeout = '{SQL_TIMEOUT}'"))


# ── 提交判断 ──────────────────────────────────────────────────────────
def _pair(kind: str, payload: dict) -> tuple[str, str | None]:
    if kind == "country":
        return payload["org_id"], None
    if kind == "same_drug":
        return payload["drug_a"], payload["drug_b"]
    return payload["org_a"], payload["org_b"]


def submit(*, kind: str, payload: dict, object_id: str | None, other_id: str | None, submitter: str, group_id: str, note: str,
           expect_claim_id: int | None, engine=None) -> dict:
    """建一条待老师过的提交。不写说法。同对象同类已有待过的返回 409。"""
    if kind not in KINDS:
        raise ReviewError(400, "bad_kind", "没有这种判断")
    obj, oth = _pair(kind, payload)
    if (object_id and object_id != obj) or (other_id and other_id != oth):
        raise ReviewError(400, "mismatch", "object_id、other_id 和 payload 里的对象对不上")
    payload = {k: v for k, v in payload.items() if k != "expect_claim_id"}
    try:
        with _engine(engine).begin() as conn:
            _timeout(conn)
            sid = conn.execute(text(
                "INSERT INTO judgment_submissions (kind, payload, object_id, other_id, submitter, group_id, note, expect_claim_id) "
                "VALUES (:k, CAST(:p AS jsonb), :o, :t, :s, :g, :n, :e) RETURNING id"),
                {"k": kind, "p": json.dumps(payload, ensure_ascii=False), "o": obj, "t": oth, "s": submitter, "g": group_id,
                 "n": note, "e": expect_claim_id}).scalar_one()
    except IntegrityError:
        raise ReviewError(409, "pending_exists", "已有人提交，等老师看") from None
    return {"id": sid, "status": "pending_teacher"}


def _sub_row(r) -> dict:
    d = dict(r)
    for k in ("submitted_at", "decided_at"):
        d[k] = d[k].isoformat() if d.get(k) else None
    return d


SUB_COLS = ("id, kind, object_id, other_id, submitter, group_id, submitted_at, status, note, decided_by, decided_at, reject_reason, "
            "judgment_id, expect_claim_id, payload")


def list_submissions(*, group_id: str | None, submitter: str | None, status: str | None, limit: int = 500, engine=None) -> dict:
    with _engine(engine).connect() as conn:
        _timeout(conn)
        rows = conn.execute(text(
            f"SELECT {SUB_COLS} FROM judgment_submissions WHERE (CAST(:g AS text) IS NULL OR group_id = :g) "
            "AND (CAST(:s AS text) IS NULL OR submitter = :s) AND (CAST(:t AS text) IS NULL OR status = :t) ORDER BY id DESC LIMIT :l"),
            {"g": group_id, "s": submitter, "t": status, "l": limit}).mappings().all()
    return {"count": len(rows), "rows": [_sub_row(r) for r in rows]}


def _locked(conn, sid: int) -> dict:
    row = conn.execute(text(f"SELECT {SUB_COLS} FROM judgment_submissions WHERE id = :i FOR UPDATE"), {"i": sid}).mappings().first()
    if not row:
        raise ReviewError(404, "no_such_submission", "没有这条提交")
    if row["status"] != "pending_teacher":
        raise ReviewError(409, "already_decided", "这条已经决定过了")
    return dict(row)


def approve(sid: int, *, decided_by: str, engine=None) -> dict:
    """通过：同一事务里调现有写函数；对象被改过（expect_claim_id 不符）或写不进去时整个回滚，提交仍是待过。"""
    try:
        with _engine(engine).begin() as conn:
            _timeout(conn)
            s = _locked(conn, sid)
            fn = judgments.JUDGMENT_KINDS[s["kind"]]
            kw = {**s["payload"], "by": decided_by}
            if s["expect_claim_id"] is not None:
                kw["expect_claim_id"] = s["expect_claim_id"]
            token = co.JUDGMENT_EXTRA.set({"submitted_by": s["submitter"], "submission_id": sid})
            try:
                out = fn(conn, **kw)
            finally:
                co.JUDGMENT_EXTRA.reset(token)
            conn.execute(text("UPDATE judgment_submissions SET status='approved', decided_by=:d, decided_at=NOW(), judgment_id=:j WHERE id=:i"),
                         {"d": decided_by, "j": out["judgment_id"], "i": sid})
    except (judgments.JudgmentError, co.CompanyError) as exc:
        raise ReviewError(409 if exc.code in CONFLICT_CODES else 400, exc.code, exc.message) from None
    return {"ok": True, "id": sid, "status": "approved", "judgment_id": out["judgment_id"], "affected": out.get("affected")}


def reject(sid: int, *, decided_by: str, reason: str, engine=None) -> dict:
    with _engine(engine).begin() as conn:
        _timeout(conn)
        _locked(conn, sid)
        conn.execute(text("UPDATE judgment_submissions SET status='rejected', decided_by=:d, decided_at=NOW(), reject_reason=:r WHERE id=:i"),
                     {"d": decided_by, "r": reason, "i": sid})
    return {"ok": True, "id": sid, "status": "rejected"}


# ── 出题 ──────────────────────────────────────────────────────────────
def _norm(s: str) -> str:
    return " ".join((s or "").casefold().split())


def known_pairs(path: Path | None = None) -> tuple[list[dict], dict]:
    """旧库人工合并的标准答案：保留的名字和被并的名字，两个写法不同（忽略大小写）才算一对；撤销过的不要。"""
    path = Path(path or KNOWN_CSV)
    if not path.exists():
        return [], {"rows": 0, "pairs": 0}
    with path.open(encoding="utf-8", newline="") as f:
        f.readline()  # 第一行是标题
        rows = list(csv.DictReader(f))
    out, seen = [], set()
    for r in rows:
        if (r.get("is_rolled_back") or "").lower() in ("t", "true", "1"):
            continue
        keeper = json.loads(r["before_snapshot"])["keeper"]
        for ab in json.loads(r["before_snapshot"])["absorbed"]:
            ka, kb = (keeper["entity_name"] or "").strip(), (ab["entity_name"] or "").strip()
            if not ka or not kb or _norm(ka) == _norm(kb) or (_norm(ka), _norm(kb)) in seen:
                continue
            seen.add((_norm(ka), _norm(kb)))
            etype = keeper.get("entity_type") or "?"
            a, b = {"name": ka, "kind": etype}, {"name": kb, "kind": etype}
            key = "known|" + hashlib.sha1(f"{_norm(ka)}|{_norm(kb)}".encode()).hexdigest()[:16]
            if hashlib.sha1(key.encode()).digest()[0] % 2:  # 哪个写法放前面按题固定、随机，免得"保留的总在前"
                a, b = b, a
            out.append({"item_key": key, "source": "known", "kind": "known_" + etype, "a": a, "b": b, "known_answer": "same"})
    return out, {"rows": len(rows), "pairs": len(out)}


def pending_items(engine) -> tuple[list[dict], dict]:
    """从等人核清单取 same_drug、same_company（成对）和 drug_link（药和它的候选对象，候选要有名字）三类。"""
    pend = judgments.pending(engine=engine)
    out, skipped = [], 0
    for r in pend["rows"]:
        if r["kind"] in ("same_drug", "same_company") and r.get("other"):
            ia, ib = sorted((r["object"]["id"], r["other"]["id"]))
            na, nb = (r["object"], r["other"]) if r["object"]["id"] == ia else (r["other"], r["object"])
            out.append({"item_key": f"pending|{r['kind']}|{ia}|{ib}", "source": "pending", "kind": r["kind"],
                        "a": {"name": na["name"], "ref": na["id"]}, "b": {"name": nb["name"], "ref": nb["id"]}, "known_answer": None})
    links = {r["object"]["id"]: r for r in pend["rows"] if r["kind"] == "drug_link"}
    if links:
        with engine.connect() as conn:
            _timeout(conn)
            cands = conn.execute(text(
                "SELECT subject_id, value->'candidates' FROM (SELECT DISTINCT ON (subject_id) subject_id, value FROM atlas_claims "
                "WHERE predicate='drug.identity' AND subject_id = ANY(:s) ORDER BY subject_id, claim_id DESC) t"), {"s": sorted(links)}).all()
            refs = {}
            for sid, cl in cands:
                for c in (cl or []):
                    ref = c.get("ref") if isinstance(c, dict) else c
                    if isinstance(ref, str) and ref.startswith("drug:"):
                        refs.setdefault(sid, []).append(ref)
            names = {r[0]: r[1] for r in conn.execute(text("SELECT object_id, name FROM atlas_objects WHERE object_id = ANY(:o)"),
                                                      {"o": sorted({x for v in refs.values() for x in v})})}
        for oid, row in links.items():
            other = next((x for x in refs.get(oid, []) if names.get(x) and x != oid), None)
            if not other:
                skipped += 1  # 候选是底图节点之类、没有名字：拼不成"两个写法"，不出题
                continue
            ia, ib = sorted((oid, other))
            na, nb = (row["object"]["name"], names[other]) if ia == oid else (names[other], row["object"]["name"])
            out.append({"item_key": f"pending|drug_link|{ia}|{ib}", "source": "pending", "kind": "drug_link",
                        "a": {"name": na, "ref": ia}, "b": {"name": nb, "ref": ib}, "known_answer": None})
    return out, {"pending_rows": len(pend["rows"]), "pending_items": len(out), "drug_link_no_pair": skipped}


def refresh_items(engine=None, known_csv: Path | None = None) -> dict:
    eng = _engine(engine)
    items, st = pending_items(eng)
    known, kst = known_pairs(known_csv)
    added = 0
    with eng.begin() as conn:
        _timeout(conn)
        for it in items + known:
            added += conn.execute(text(
                "INSERT INTO label_items (item_key, source, kind, a, b, known_answer) VALUES (:k, :s, :kd, CAST(:a AS jsonb), CAST(:b AS jsonb), :ka) "
                "ON CONFLICT (item_key) DO NOTHING"),
                {"k": it["item_key"], "s": it["source"], "kd": it["kind"], "a": json.dumps(it["a"], ensure_ascii=False),
                 "b": json.dumps(it["b"], ensure_ascii=False), "ka": it["known_answer"]}).rowcount
        total = conn.execute(text("SELECT count(*) FROM label_items")).scalar_one()
    return {"ok": True, "added": added, "total": total, "known_pairs": kst["pairs"], "known_rows": kst["rows"], **st}


# ── 标注 ──────────────────────────────────────────────────────────────
OPEN_FOR = ("SELECT i.item_id FROM label_items i LEFT JOIN label_answers a ON a.item_id = i.item_id GROUP BY i.item_id "
            "HAVING count(a.id) < 2 AND NOT (bool_or(a.labeler = :l) IS TRUE)")


def next_item(*, labeler: str, group_id: str | None = None, engine=None) -> dict:
    """给这个人一道还没满两人、他没标过的题；先补只差一人的。不返回已知答案、不返回别人的答案。"""
    with _engine(engine).connect() as conn:
        _timeout(conn)
        row = conn.execute(text(
            "SELECT i.item_id, i.a, i.b FROM label_items i WHERE i.item_id IN (" + OPEN_FOR + ") "
            "ORDER BY (SELECT count(*) FROM label_answers x WHERE x.item_id = i.item_id) DESC, i.item_id LIMIT 1"), {"l": labeler}).first()
        left = conn.execute(text(f"SELECT count(*) FROM ({OPEN_FOR}) t"), {"l": labeler}).scalar_one()
    if not row:
        return {"item_id": None, "a": None, "b": None, "remaining": 0}
    return {"item_id": row[0], "a": row[1], "b": row[2], "remaining": left}


def answer(item_id: int, *, labeler: str, group_id: str, answer: str, note: str, engine=None) -> dict:
    try:
        with _engine(engine).begin() as conn:
            _timeout(conn)
            if not conn.execute(text("SELECT 1 FROM label_items WHERE item_id=:i FOR UPDATE"), {"i": item_id}).first():
                raise ReviewError(404, "no_such_item", "没有这道题")
            if conn.execute(text("SELECT count(*) FROM label_answers WHERE item_id=:i"), {"i": item_id}).scalar_one() >= 2:
                raise ReviewError(409, "item_full", "这道题已经有两人标过了")
            conn.execute(text("INSERT INTO label_answers (item_id, labeler, group_id, answer, note) VALUES (:i, :l, :g, :a, :n)"),
                         {"i": item_id, "l": labeler, "g": group_id, "a": answer, "n": note})
    except IntegrityError:
        raise ReviewError(409, "already_answered", "你已经标过这道题") from None
    return {"ok": True, "item_id": item_id}


def _items_view(conn, where: str, params: dict, limit: int) -> list[dict]:
    rows = conn.execute(text(
        "SELECT i.item_id, i.kind, i.a, i.b, i.known_answer, d.decided_by, d.answer AS d_answer, d.decided_at, "
        "(SELECT coalesce(jsonb_agg(jsonb_build_object('labeler', x.labeler, 'group_id', x.group_id, 'answer', x.answer, 'note', x.note, "
        "'labeled_at', x.labeled_at) ORDER BY x.id), '[]'::jsonb) FROM label_answers x WHERE x.item_id = i.item_id) AS answers "
        f"FROM label_items i LEFT JOIN label_decisions d ON d.item_id = i.item_id WHERE {where} ORDER BY i.item_id LIMIT :limit"),
        {**params, "limit": limit}).mappings().all()
    out = []
    for r in rows:
        ans = r["answers"]
        both = len(ans) == 2
        agree = (ans[0]["answer"] == ans[1]["answer"]) if both else None
        row = {"item_id": r["item_id"], "kind": r["kind"], "a": r["a"], "b": r["b"], "answers": ans, "agree": agree,
               "disputed": bool(both and not agree and not r["decided_by"]),
               "decision": {"decided_by": r["decided_by"], "answer": r["d_answer"], "decided_at": r["decided_at"].isoformat()} if r["decided_by"] else None}
        if r["known_answer"]:
            row["known_answer"] = r["known_answer"]
            for x in ans:
                x["correct"] = x["answer"] == r["known_answer"]
        out.append(row)
    return out


def list_labels(*, group_id: str | None, labeler: str | None, limit: int = 1000, engine=None) -> dict:
    with _engine(engine).connect() as conn:
        _timeout(conn)
        rows = _items_view(conn, "EXISTS (SELECT 1 FROM label_answers y WHERE y.item_id = i.item_id "
                                 "AND (CAST(:g AS text) IS NULL OR y.group_id = :g) AND (CAST(:l AS text) IS NULL OR y.labeler = :l))",
                           {"g": group_id, "l": labeler}, limit)
    return {"count": len(rows), "rows": rows}


def disputes(*, group_id: str | None, limit: int = 1000, engine=None) -> dict:
    with _engine(engine).connect() as conn:
        _timeout(conn)
        rows = _items_view(conn, "NOT EXISTS (SELECT 1 FROM label_decisions d2 WHERE d2.item_id = i.item_id) "
                                 "AND (SELECT count(*) FROM label_answers z WHERE z.item_id = i.item_id) = 2 "
                                 "AND (SELECT count(DISTINCT z.answer) FROM label_answers z WHERE z.item_id = i.item_id) = 2 "
                                 "AND (CAST(:g AS text) IS NULL OR EXISTS (SELECT 1 FROM label_answers y WHERE y.item_id = i.item_id AND y.group_id = :g))",
                           {"g": group_id}, limit)
    return {"count": len(rows), "rows": rows}


def decide(item_id: int, *, decided_by: str, answer: str, engine=None) -> dict:
    with _engine(engine).begin() as conn:
        _timeout(conn)
        if not conn.execute(text("SELECT 1 FROM label_items WHERE item_id=:i FOR UPDATE"), {"i": item_id}).first():
            raise ReviewError(404, "no_such_item", "没有这道题")
        n, kinds = conn.execute(text("SELECT count(*), count(DISTINCT answer) FROM label_answers WHERE item_id=:i"), {"i": item_id}).one()
        if n < 2 or kinds < 2:
            raise ReviewError(409, "not_disputed", "这道题两人还没标完或答案一致，不用老师定")
        if conn.execute(text("SELECT 1 FROM label_decisions WHERE item_id=:i"), {"i": item_id}).first():
            raise ReviewError(409, "already_decided", "这道题老师已经定过了")
        conn.execute(text("INSERT INTO label_decisions (item_id, decided_by, answer) VALUES (:i, :d, :a)"), {"i": item_id, "d": decided_by, "a": answer})
    return {"ok": True, "item_id": item_id, "answer": answer}
