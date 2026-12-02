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
from core_engine import drug_link_view as dlv
from core_engine import evidence as ev
from core_engine import evidence_panels as EP
from core_engine import judgments

SQL_TIMEOUT = "30s"
KINDS = ("country", "same_drug", "same_company", "drug_link", "not_drug_name")
DRUG_LINK_CHOICES = (None, "unsure", "not_drug", "none_of_these", "insufficient")  # 认药：认到某个候选（空）、拿不准、这不是药名、都不是、依据不够
NAME_CHOICES = ("is_drug", "not_drug", "unsure", "insufficient")  # 是不是药名（M69 第二段 R7）：一定带 choice；前两种老师通过写 drug.name_check
NAME_VERDICT = {"is_drug": "drug_name", "not_drug": "not_drug_name"}
KIND_FN = {"drug_link": "link_drug", "not_drug_name": "name_check"}  # 学生提交的种类名到判断函数表里的名字
KNOWN_CSV = Path("/data/dumps-zk/zk_legacy-entity_merge_log-人工-M68第一批标准答案-20261202.csv")
REASONS_JSON = Path(__file__).resolve().parents[1] / "config" / "review_reasons.json"
ANSWERS = ("same", "different", "unsure", "not_drug")


def reasons() -> dict:
    """选"是同一个"时可选的理由（放配置，改文件即可）。"""
    return json.loads(REASONS_JSON.read_text(encoding="utf-8"))


FIRST_BATCH_LAST_TIER = judgments.STUDENT_LAST_TIER  # 学生第一批只发人核清单的前四档（带剂量真药、卡和命中里的药、中国申办方三期、监管名单），其余等小类抽检结果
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
    if kind in ("drug_link", "not_drug_name"):
        return payload["drug"], None
    if kind == "same_drug":
        return payload["drug_a"], payload["drug_b"]
    return payload["org_a"], payload["org_b"]


def squash(name: str | None) -> str:
    """去掉大小写、空格、连字符（各种横线）后的样子：“只差大小写、空格、连字符”这条理由只在这个样子相同时才成立。"""
    return "".join(ch for ch in (name or "").casefold() if not ch.isspace() and ch not in "-‐‑‒–—―−_")


def judgment_key(kind: str, a: str, b: str | None) -> str:
    x, y = sorted((a, b or ""))
    return f"{kind}|{x}|{y}"


def claim(*, task: str, assignee: str, group_id: str, want: int, candidates: list[dict], engine=None) -> dict:
    """按候选的顺序给这个人分条：每条最多分给两个人、他没分到过、两边都有出处（判断）才分；分到够数为止。返回他全部分到的条。"""
    if task not in ("judgment", "label"):
        raise ReviewError(400, "bad_task", "没有这种任务")
    new, looked = 0, 0
    with _engine(engine).begin() as conn:
        _timeout(conn)
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('review_assignments'))"))  # 同时分条的人排队，免得同一条分给第三个人
        have = {r[0] for r in conn.execute(text("SELECT item_key FROM review_assignments WHERE task=:t AND assignee=:a"), {"t": task, "a": assignee})}
        for c in candidates:
            if new >= want:
                break
            looked += 1
            key = c["key"]
            if key in have:
                continue
            if conn.execute(text("SELECT count(*) FROM review_assignments WHERE task=:t AND item_key=:k"), {"t": task, "k": key}).scalar_one() >= 2:
                continue
            if task == "judgment" and key.startswith("drug_link|"):  # 认药：写法一边有出处、至少一个候选有卡才发（候选现算）
                if not dlv.view(conn, c["object_id"])["ok"]:
                    continue
            elif task == "judgment" and not ev.all_visible(ev.sides_for(conn, c["object_id"], c.get("other_id"))):
                continue
            conn.execute(text("INSERT INTO review_assignments (task, item_key, assignee, group_id) VALUES (:t, :k, :a, :g)"),
                         {"t": task, "k": key, "a": assignee, "g": group_id})
            have.add(key)
            new += 1
    # looked：这次看了几个候选；not_looked：够数就停了、没看的还有几个（雷达分批送候选，靠它知道要不要接着送）
    return {"keys": sorted(have), "new": new, "looked": looked, "not_looked": len(candidates) - looked}


def assigned(*, task: str, assignee: str, engine=None) -> dict:
    with _engine(engine).connect() as conn:
        _timeout(conn)
        keys = [r[0] for r in conn.execute(text("SELECT item_key FROM review_assignments WHERE task=:t AND assignee=:a ORDER BY id"), {"t": task, "a": assignee})]
    return {"keys": keys}


def submit(*, kind: str, payload: dict, object_id: str | None, other_id: str | None, submitter: str, group_id: str, note: str,
           expect_claim_id: int | None, choice: str | None = None, reason_code: str | None = None, seconds: int | None = None,
           source_opened: list | None = None, pick_shown: bool = False, disagree_note: str | None = None, engine=None) -> dict:
    """建一条待老师过的提交。不写说法。同对象同类已有待过的返回 409。"""
    if kind not in KINDS:
        raise ReviewError(400, "bad_kind", "没有这种判断")
    obj, oth = _pair(kind, payload)
    if (object_id and object_id != obj) or (other_id and other_id != oth):
        raise ReviewError(400, "mismatch", "object_id、other_id 和 payload 里的对象对不上")
    payload = {k: v for k, v in payload.items() if k != "expect_claim_id"}
    if kind == "drug_link":
        if choice not in DRUG_LINK_CHOICES:
            raise ReviewError(400, "bad_choice", "这一类判断没有这个选项")
    elif kind == "not_drug_name":
        if choice not in NAME_CHOICES:
            raise ReviewError(400, "bad_choice", "是不是药名要选：是药名、不是药名、拿不准或依据不够")
    elif choice not in (None, "unsure", "not_drug", "insufficient") or (choice == "not_drug" and kind != "same_drug"):
        raise ReviewError(400, "bad_choice", "这一类判断没有这个选项")
    if kind == "drug_link":
        if choice is None:
            if not payload.get("anchor"):
                raise ReviewError(400, "bad_candidate", "没有选候选")
            cfg = reasons()
            if reason_code not in {r["code"] for r in cfg["same_reasons"]}:
                raise ReviewError(422, "reason_required", "认到某一个候选要从理由里选一条")
            if reason_code == "other" and len((note or "").strip()) < cfg.get("other_note_min", 6):
                raise ReviewError(422, "reason_note", "选“其他”要在说明里写清楚")
        else:
            reason_code = None
    elif kind == "not_drug_name":  # 选"不是药名"要说是哪一类（剂量频次、组别……），其他选项不带理由
        if choice == "not_drug":
            cfg = reasons()
            if reason_code not in {r["code"] for r in cfg.get("not_drug_reasons", [])}:
                raise ReviewError(422, "reason_required", "选“不是药名”要说是哪一类")
            if reason_code == "other" and len((note or "").strip()) < cfg.get("other_note_min", 6):
                raise ReviewError(422, "reason_note", "选“其他”要在说明里写清楚")
        else:
            reason_code = None
    elif kind == "country" and choice is None:  # 改版：判国别要选“凭哪一条”
        basis = {r["code"]: r.get("side", "any") for r in reasons().get("country_basis", [])}
        if reason_code not in basis:
            raise ReviewError(422, "reason_required", "判国别要从“凭哪一条”里选一条")
        if basis[reason_code] not in ("any", "cn" if str(payload.get("country", "")).upper() == "CN" else "not_cn"):
            raise ReviewError(422, "reason_side", "选的理由和判的国别对不上")
        if reason_code == "other" and len((note or "").strip()) < reasons().get("other_note_min", 6):
            raise ReviewError(422, "reason_note", "选“其他”要在说明里写清楚")
    elif choice is None and payload.get("verdict") == "same" and kind in ("same_drug", "same_company"):
        cfg = reasons()
        if reason_code not in {r["code"] for r in cfg["same_reasons"]}:
            raise ReviewError(422, "reason_required", "选“是同一个”要从理由里选一条")
        if reason_code == "other" and len((note or "").strip()) < cfg.get("other_note_min", 6):
            raise ReviewError(422, "reason_note", "选“其他”要在说明里写清楚")
    elif choice is not None or payload.get("verdict") != "same":
        reason_code = None
    with _engine(engine).connect() as conn:  # 两边都要有看得见的出处（试验，或清单那行的来历说明）才让判；还要是分给他的
        _timeout(conn)
        if kind == "drug_link":
            v = dlv.view(conn, obj)
            if not v["ok"]:
                raise ReviewError(409, "no_evidence", "这一条的写法没有出处或没有可选的候选，先不能判")
            sides = [v["spelling_side"]]
            if choice is None:
                cand = dlv.find(conn, obj, payload["anchor"])
                if not cand:
                    raise ReviewError(400, "bad_candidate", "这个候选不在程序给的候选里")
                allowed = dlv.reasons_allowed(v["name"], cand)
                if reason_code in allowed and not allowed[reason_code]:
                    raise ReviewError(422, "reason_mismatch", "这个理由对这个写法和候选不成立")
                payload = {**payload, "cand": {k: cand[k] for k in ("cid", "anchor", "name", "source", "source_text", "card")}}
                if expect_claim_id is None:  # 通过时对象被别人改过就挡下
                    expect_claim_id = conn.execute(text("SELECT max(claim_id) FROM atlas_claims WHERE subject_id = :o AND predicate = 'drug.identity'"), {"o": obj}).scalar()
        else:
            sides = ev.sides_for(conn, obj, oth)
            if not ev.all_visible(sides):
                raise ReviewError(409, "no_evidence", "这一条有一边看不到出处，先不能判")
            if kind == "not_drug_name" and expect_claim_id is None and choice in NAME_VERDICT:  # 通过时这个写法被别人判过就挡下
                expect_claim_id = conn.execute(text("SELECT max(claim_id) FROM atlas_claims WHERE subject_id = :o AND predicate = 'drug.name_check'"), {"o": obj}).scalar()
        if kind not in ("drug_link", "not_drug_name") and reason_code == "case_space_hyphen" and (len(sides) < 2 or not sides[0]["name"] or squash(sides[0]["name"]) != squash(sides[1]["name"])):
            raise ReviewError(422, "reason_mismatch", "这两个写法去掉大小写、空格、连字符后并不相同，不能选“只差大小写、空格、连字符”")
        pick = EP.program_pick(conn, kind, obj, oth)  # 初判由后端算，不信前端；人选完才显示，不一致必须写说明
        answer = None if choice is not None else payload.get("country") if kind == "country" else payload.get("verdict") if kind == "same_drug" else None
        dif = EP.differs(kind, pick, answer)  # 国别比判的国家，同药比 verdict（same 算一致）
        if dif and len((disagree_note or "").strip()) < reasons().get("other_note_min", 6):
            raise ReviewError(422, "disagree_required", "和程序初判不一致，必须写一句说明（会标给老师）")
        if not conn.execute(text("SELECT 1 FROM review_assignments WHERE task='judgment' AND item_key=:k AND assignee=:a"),
                            {"k": judgment_key(kind, obj, oth), "a": submitter}).first():
            raise ReviewError(409, "not_assigned", "这一条没有分给你")
    try:
        with _engine(engine).begin() as conn:
            _timeout(conn)
            sid = conn.execute(text(
                "INSERT INTO judgment_submissions (kind, payload, object_id, other_id, submitter, group_id, note, expect_claim_id, "
                "choice, reason_code, seconds, source_opened, program_pick, program_pick_shown, disagree_note) VALUES (:k, CAST(:p AS jsonb), :o, :t, :s, :g, :n, :e, :c, :r, :x, "
                "CAST(:so AS jsonb), :pp, :ps, :dn) RETURNING id"),
                {"k": kind, "p": json.dumps(payload, ensure_ascii=False), "o": obj, "t": oth, "s": submitter, "g": group_id,
                 "n": note, "e": expect_claim_id, "c": choice, "r": reason_code, "x": seconds,
                 "so": json.dumps([str(u)[:500] for u in (source_opened or [])[:30]], ensure_ascii=False),
                 "pp": pick["pick"] if pick else None, "ps": bool(pick_shown), "dn": (disagree_note or "").strip() or None}).scalar_one()
    except IntegrityError:
        raise ReviewError(409, "pending_exists", "已有人提交，等老师看") from None
    return {"id": sid, "status": "pending_teacher"}


def _sub_row(r) -> dict:
    d = dict(r)
    for k in ("submitted_at", "decided_at"):
        d[k] = d[k].isoformat() if d.get(k) else None
    return d


SUB_COLS = ("id, kind, object_id, other_id, submitter, group_id, submitted_at, status, note, decided_by, decided_at, reject_reason, "
            "judgment_id, expect_claim_id, payload, choice, reason_code, seconds, source_opened, program_pick, program_pick_shown, disagree_note")


# 这条提交通过时写的判断后来被撤销了（提交表的 status 仍是 approved）：雷达"已占"和 teacher-batch 都不再算它
REVOKED_COL = ("EXISTS (SELECT 1 FROM atlas_claims rv WHERE rv.predicate = 'human.judgment' "
               "AND rv.value->>'revokes' = judgment_submissions.judgment_id::text) AS judgment_revoked")


def _page_info(total: int, offset: int, returned: int) -> dict:
    """真要截断时说清楚还有多少没给（T1-03）。"""
    remaining = max(total - offset - returned, 0)
    return {"total": total, "offset": offset, "remaining": remaining, "next_offset": offset + returned if remaining else None}


def list_submissions(*, group_id: str | None, submitter: str | None, status: str | None, limit: int = 500, offset: int = 0, engine=None) -> dict:
    where = ("WHERE (CAST(:g AS text) IS NULL OR group_id = :g) AND (CAST(:s AS text) IS NULL OR submitter = :s) "
             "AND (CAST(:t AS text) IS NULL OR status = :t)")
    p = {"g": group_id, "s": submitter, "t": status}
    with _engine(engine).connect() as conn:
        _timeout(conn)
        rows = conn.execute(text(f"SELECT {SUB_COLS}, {REVOKED_COL} FROM judgment_submissions {where} ORDER BY id DESC LIMIT :l OFFSET :o"),
                            {**p, "l": limit, "o": offset}).mappings().all()
        total = conn.execute(text(f"SELECT count(*) FROM judgment_submissions {where}"), p).scalar_one()
    return {"count": len(rows), "rows": [_sub_row(r) for r in rows], **_page_info(total, offset, len(rows))}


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
            if s["submitter"] == decided_by:  # M69 第二段 Q7：老师也能提交（只给老师判的那 36 条），自己提交的要另一位老师通过
                raise ReviewError(409, "self_approve", "自己提交的不能自己通过，请另一位老师通过")
            drug = (s["payload"] or {}).get("drug")
            if s["kind"] == "not_drug_name" and s["choice"] in NAME_VERDICT:  # R7：是药名 / 不是药名，写 drug.name_check
                fn = judgments.JUDGMENT_KINDS[judgments.KIND_NAME_CHECK]
                kw = {"drug": drug, "verdict": NAME_VERDICT[s["choice"]], "note": s["note"], "by": decided_by}
                if s["expect_claim_id"] is not None:
                    kw["expect_claim_id"] = s["expect_claim_id"]
            elif s["kind"] == "drug_link" and s["choice"] == "not_drug":  # Q3：认药条里判"这不是药名"，通过后同样写成不是药名
                fn = judgments.JUDGMENT_KINDS[judgments.KIND_NAME_CHECK]  # expect_claim_id 记的是认药那条，这里不用
                kw = {"drug": drug, "verdict": "not_drug_name", "note": s["note"], "by": decided_by}
            elif s["choice"]:  # 拿不准 / 都不是 / 依据不够：老师看过即可，不写任何说法
                conn.execute(text("UPDATE judgment_submissions SET status='approved', decided_by=:d, decided_at=NOW() WHERE id=:i"),
                             {"d": decided_by, "i": sid})
                return {"ok": True, "id": sid, "status": "approved", "judgment_id": None, "affected": None}
            else:
                fn = judgments.JUDGMENT_KINDS[KIND_FN.get(s["kind"], s["kind"])]
                kw = {**s["payload"], "by": decided_by}
                if s["expect_claim_id"] is not None:
                    kw["expect_claim_id"] = s["expect_claim_id"]
            token = co.JUDGMENT_EXTRA.set({"submitted_by": s["submitter"], "submission_id": sid,
                                           "submitted_at": s["submitted_at"].isoformat() if s.get("submitted_at") else None})
            try:
                out = fn(conn, **kw)
            finally:
                co.JUDGMENT_EXTRA.reset(token)
            conn.execute(text("UPDATE judgment_submissions SET status='approved', decided_by=:d, decided_at=NOW(), judgment_id=:j WHERE id=:i"),
                         {"d": decided_by, "j": out["judgment_id"], "i": sid})
    except (judgments.JudgmentError, co.CompanyError) as exc:
        raise ReviewError(409 if exc.code in CONFLICT_CODES else 400, exc.code, exc.message) from None
    return {"ok": True, "id": sid, "status": "approved", "judgment_id": out["judgment_id"], "affected": out.get("affected"),
            **({"followed": out.get("followed", 0)} if s["kind"] in ("drug_link", "not_drug_name") else {})}  # 同写法另外几个跟着连 / 跟着判了


def teacher_batch_status(engine=None) -> dict:
    """只给老师判的 36 条（M69 第二段 Q1）现在怎样：每条有没有通过的认药、认到的是不是程序原来自动连的那个（expect_anchor）。
    36 条都对 → all_correct（可以整类 promote-eligible）；有一条不对 → any_wrong（整类留候选）。只读。"""
    batch = judgments.teacher_batch()
    items = batch.get("items", [])
    ids = [x["object_id"] for x in items]
    with _engine(engine).connect() as conn:
        _timeout(conn)
        subs = {}
        for r in conn.execute(text(f"SELECT {SUB_COLS}, {REVOKED_COL} FROM judgment_submissions WHERE object_id = ANY(:o) AND kind IN ('drug_link', 'not_drug_name') "
                                   "ORDER BY id"), {"o": ids}).mappings():
            subs.setdefault(r["object_id"], []).append(dict(r))
        live = {}  # 对象上还有效（没撤销）的认药判断和它的锚点
        for cid, v in conn.execute(text(
                "SELECT c.claim_id, c.value FROM atlas_claims c WHERE c.predicate = 'human.judgment' AND c.subject_id = ANY(:o) "
                "AND c.value->>'kind' = 'link_drug' AND c.value->>'action' = 'confirm' AND NOT EXISTS (SELECT 1 FROM atlas_claims r "
                "WHERE r.predicate = 'human.judgment' AND r.value->>'revokes' = c.claim_id::text) ORDER BY c.claim_id"), {"o": ids}):
            live[v["object"]] = {"judgment_id": cid, "anchor": (v.get("target") or {}).get("anchor")}
    out = []
    for x in items:
        mine = subs.get(x["object_id"], [])
        approved = [s for s in mine if s["status"] == "approved" and not s["judgment_revoked"]]  # 判断已撤销的提交不算
        j = live.get(x["object_id"])
        if j:
            state = "correct" if j["anchor"] == x["expect_anchor"] else "wrong"
        elif any(s["choice"] in ("none_of_these", "not_drug") for s in approved):
            state = "wrong"  # 老师认为都不是 / 不是药名：程序原来连的不对
        elif approved:
            state = "unsure"  # 拿不准、依据不够：不算对
        else:
            state = "pending" if any(s["status"] == "pending_teacher" for s in mine) else "open"
        out.append({**x, "state": state, "judgment": j, "submissions": [{k: s[k] for k in ("id", "status", "submitter", "decided_by", "choice")} for s in mine]})
    n = {k: sum(1 for r in out if r["state"] == k) for k in ("correct", "wrong", "unsure", "pending", "open")}
    return {"subclass": batch.get("subclass"), "total": len(out), **n, "all_correct": bool(out) and n["correct"] == len(out),
            "any_wrong": n["wrong"] > 0, "items": out}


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
            texts = ev.split_origin(r.get("reason"), [na["name"], nb["name"]])
            out.append({"item_key": f"pending|{r['kind']}|{ia}|{ib}", "source": "pending", "kind": r["kind"],
                        "a": {"name": na["name"], "ref": na["id"], "origin": texts[0]}, "b": {"name": nb["name"], "ref": nb["id"], "origin": texts[1]},
                        "known_answer": None})
    held = sum(1 for r in pend["rows"] if r["kind"] == "drug_link" and r.get("tier", 0) > FIRST_BATCH_LAST_TIER)
    links = {r["object"]["id"]: r for r in pend["rows"] if r["kind"] == "drug_link" and r.get("tier", 0) <= FIRST_BATCH_LAST_TIER}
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
            why = row.get("reason") or None
            out.append({"item_key": f"pending|drug_link|{ia}|{ib}", "source": "pending", "kind": "drug_link",
                        "a": {"name": na, "ref": ia, "origin": why if ia == oid else None}, "b": {"name": nb, "ref": ib, "origin": why if ib == oid else None},
                        "known_answer": None})
    return out, {"pending_rows": len(pend["rows"]), "pending_items": len(out), "drug_link_no_pair": skipped, "drug_link_held_back": held}


def refresh_items(engine=None, known_csv: Path | None = None) -> dict:
    eng = _engine(engine)
    items, st = pending_items(eng)
    known, kst = known_pairs(known_csv)
    added, no_evidence = 0, 0
    with eng.connect() as conn:  # 出题只出取得到依据的：有对象编号的用一次全表的药/公司试验对照，旧库名字逐个按原话找
        _timeout(conn)
        with_trials = set(judgments.drug_trials(conn)) | set(judgments.org_trials(conn))
        keep = []
        for it in items + known:
            if all(x.get("ref") for x in (it["a"], it["b"])):  # 两边都要有看得见的出处：有试验，或带着清单那行的来历说明
                ok = all(x["ref"] in with_trials or x.get("origin") for x in (it["a"], it["b"]))
            else:
                ok = ev.all_visible(item_evidence(conn, -1 - len(keep), it["a"], it["b"], it["kind"]))
                _EVIDENCE.pop(-1 - len(keep), None)
            if ok:
                keep.append(it)
            else:
                no_evidence += 1
    with eng.begin() as conn:
        _timeout(conn)
        for it in keep:
            added += conn.execute(text(
                "INSERT INTO label_items (item_key, source, kind, a, b, known_answer) VALUES (:k, :s, :kd, CAST(:a AS jsonb), CAST(:b AS jsonb), :ka) "
                "ON CONFLICT (item_key) DO NOTHING"),
                {"k": it["item_key"], "s": it["source"], "kd": it["kind"], "a": json.dumps(it["a"], ensure_ascii=False),
                 "b": json.dumps(it["b"], ensure_ascii=False), "ka": it["known_answer"]}).rowcount
        total = conn.execute(text("SELECT count(*) FROM label_items")).scalar_one()
    return {"ok": True, "added": added, "total": total, "known_pairs": kst["pairs"], "known_rows": kst["rows"], "no_evidence": no_evidence, **st}


# ── 标注 ──────────────────────────────────────────────────────────────
OPEN_FOR = ("SELECT i.item_id FROM label_items i LEFT JOIN label_answers a ON a.item_id = i.item_id GROUP BY i.item_id "
            "HAVING count(a.id) < 2 AND NOT (bool_or(a.labeler = :l) IS TRUE)")


_EVIDENCE: dict[int, list[dict]] = {}  # 题的依据按题号记着（题和试验说法在一次运行里不变；重启即清）


def item_evidence(conn, item_id: int, a: dict, b: dict, kind: str = "") -> list[dict]:
    """题两边的依据。有对象编号按编号，旧库名字按登记里的原话（公司按申办方、其他按药名）。"""
    if item_id not in _EVIDENCE:
        etype = (kind or "").removeprefix("known_") or None
        if len(_EVIDENCE) > 20000:
            _EVIDENCE.clear()
        _EVIDENCE[item_id] = [ev.for_item_side(conn, x, etype if not x.get("ref") else None) for x in (a, b)]
    return _EVIDENCE[item_id]


def item_evidence_by_id(item_id: int, engine=None) -> dict:
    with _engine(engine).connect() as conn:
        _timeout(conn)
        row = conn.execute(text("SELECT a, b, kind FROM label_items WHERE item_id = :i"), {"i": item_id}).first()
        if not row:
            raise ReviewError(404, "no_such_item", "没有这道题")
        return {"item_id": item_id, "evidence": item_evidence(conn, item_id, row[0], row[1], row[2])}


def next_item(*, labeler: str, group_id: str | None = None, engine=None) -> dict:
    """给这个人一道题：先是已经分给他、他还没答的；没有就新分一道（还没分满两人、他没分到过、先补只差一人的、两边都有出处）。
    同一道题最多分给两个人。不返回已知答案、不返回别人的答案。"""
    with _engine(engine).begin() as conn:
        _timeout(conn)
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('review_assignments'))"))
        done = conn.execute(text("SELECT count(*) FROM label_answers WHERE labeler=:l"), {"l": labeler}).scalar_one()

        def out(row):
            n = conn.execute(text("SELECT count(*) FROM review_assignments WHERE task='label' AND assignee=:l"), {"l": labeler}).scalar_one()
            return {"item_id": row[0], "a": row[1], "b": row[2], "assigned": n, "done": done, "evidence": item_evidence(conn, row[0], row[1], row[2], row[3])}

        mine = conn.execute(text(
            "SELECT i.item_id, i.a, i.b, i.kind FROM label_items i JOIN review_assignments r ON r.task='label' AND r.item_key = CAST(i.item_id AS text) "
            "AND r.assignee = :l WHERE NOT EXISTS (SELECT 1 FROM label_answers x WHERE x.item_id = i.item_id AND x.labeler = :l) ORDER BY r.id LIMIT 1"),
            {"l": labeler}).first()
        if mine:
            return out(mine)
        rows = conn.execute(text(
            "SELECT i.item_id, i.a, i.b, i.kind FROM label_items i WHERE (SELECT count(*) FROM review_assignments r WHERE r.task='label' "
            "AND r.item_key = CAST(i.item_id AS text)) < 2 AND NOT EXISTS (SELECT 1 FROM review_assignments r WHERE r.task='label' "
            "AND r.item_key = CAST(i.item_id AS text) AND r.assignee = :l) "
            "ORDER BY (SELECT count(*) FROM review_assignments r WHERE r.task='label' AND r.item_key = CAST(i.item_id AS text)) DESC, i.item_id LIMIT 60"),
            {"l": labeler}).all()
        for row in rows:  # 两边都有看得见的出处的才发
            if ev.all_visible(item_evidence(conn, row[0], row[1], row[2], row[3])):
                conn.execute(text("INSERT INTO review_assignments (task, item_key, assignee, group_id) VALUES ('label', CAST(:k AS text), :l, :g)"),
                             {"k": str(row[0]), "l": labeler, "g": group_id or ""})
                return out(row)
        n = conn.execute(text("SELECT count(*) FROM review_assignments WHERE task='label' AND assignee=:l"), {"l": labeler}).scalar_one()
    return {"item_id": None, "a": None, "b": None, "assigned": n, "done": done}


def answer(item_id: int, *, labeler: str, group_id: str, answer: str, note: str, seconds: int | None = None, engine=None) -> dict:
    try:
        with _engine(engine).begin() as conn:
            _timeout(conn)
            if not conn.execute(text("SELECT 1 FROM label_items WHERE item_id=:i FOR UPDATE"), {"i": item_id}).first():
                raise ReviewError(404, "no_such_item", "没有这道题")
            if not conn.execute(text("SELECT 1 FROM review_assignments WHERE task='label' AND item_key=CAST(:i AS text) AND assignee=:l"),
                                {"i": item_id, "l": labeler}).first():
                raise ReviewError(409, "not_assigned", "这道题没有分给你")
            if conn.execute(text("SELECT count(*) FROM label_answers WHERE item_id=:i"), {"i": item_id}).scalar_one() >= 2:
                raise ReviewError(409, "item_full", "这道题已经有两人标过了")
            conn.execute(text("INSERT INTO label_answers (item_id, labeler, group_id, answer, note, seconds) VALUES (:i, :l, :g, :a, :n, :x)"),
                         {"i": item_id, "l": labeler, "g": group_id, "a": answer, "n": note, "x": seconds})
    except IntegrityError:
        raise ReviewError(409, "already_answered", "你已经标过这道题") from None
    return {"ok": True, "item_id": item_id}


def _items_total(conn, where: str, params: dict) -> int:
    return conn.execute(text(f"SELECT count(*) FROM label_items i WHERE {where}"), params).scalar_one()


def _items_view(conn, where: str, params: dict, limit: int, offset: int = 0) -> list[dict]:
    rows = conn.execute(text(
        "SELECT i.item_id, i.kind, i.a, i.b, i.known_answer, d.decided_by, d.answer AS d_answer, d.decided_at, "
        "(SELECT coalesce(jsonb_agg(jsonb_build_object('labeler', x.labeler, 'group_id', x.group_id, 'answer', x.answer, 'note', x.note, "
        "'labeled_at', x.labeled_at, 'seconds', x.seconds) ORDER BY x.id), '[]'::jsonb) FROM label_answers x WHERE x.item_id = i.item_id) AS answers "
        f"FROM label_items i LEFT JOIN label_decisions d ON d.item_id = i.item_id WHERE {where} ORDER BY i.item_id LIMIT :limit OFFSET :offset"),
        {**params, "limit": limit, "offset": offset}).mappings().all()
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


def list_labels(*, group_id: str | None, labeler: str | None, limit: int = 1000, offset: int = 0, engine=None) -> dict:
    where = ("EXISTS (SELECT 1 FROM label_answers y WHERE y.item_id = i.item_id "
             "AND (CAST(:g AS text) IS NULL OR y.group_id = :g) AND (CAST(:l AS text) IS NULL OR y.labeler = :l))")
    p = {"g": group_id, "l": labeler}
    with _engine(engine).connect() as conn:
        _timeout(conn)
        rows = _items_view(conn, where, p, limit, offset)
        total = _items_total(conn, where, p)
    return {"count": len(rows), "rows": rows, **_page_info(total, offset, len(rows))}


def disputes(*, group_id: str | None, limit: int = 1000, offset: int = 0, engine=None) -> dict:
    where = ("NOT EXISTS (SELECT 1 FROM label_decisions d2 WHERE d2.item_id = i.item_id) "
             "AND (SELECT count(*) FROM label_answers z WHERE z.item_id = i.item_id) = 2 "
             "AND (SELECT count(DISTINCT z.answer) FROM label_answers z WHERE z.item_id = i.item_id) = 2 "
             "AND (CAST(:g AS text) IS NULL OR EXISTS (SELECT 1 FROM label_answers y WHERE y.item_id = i.item_id AND y.group_id = :g))")
    p = {"g": group_id}
    with _engine(engine).connect() as conn:
        _timeout(conn)
        rows = _items_view(conn, where, p, limit, offset)
        total = _items_total(conn, where, p)
    return {"count": len(rows), "rows": rows, **_page_info(total, offset, len(rows))}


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
