"""公网审核：学生提交的判断（先待老师过）和标注题。写口要管理员口令（同 judgments 的写口），读口不要（内网）。
账号只用 public_id（如 u7f3a21），这里不收、不存人名。逻辑见 core_engine/submissions.py。"""
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from api.admin_auth import require_admin
from api.routers.judgments import CountryIn, SameCompanyIn, SameDrugIn
from core_engine import submissions as S

ACCOUNT = r"^[A-Za-z0-9_-]{2,40}$"  # 账号编号；中文人名过不了这条
MODELS = {"country": CountryIn, "same_drug": SameDrugIn, "same_company": SameCompanyIn}

class DrugLinkIn(BaseModel):
    """认药：学生对一个写法（代表药对象）选候选、都不是、不是药名或拿不准。后三种不带 anchor。"""
    model_config = ConfigDict(extra="forbid")
    drug: str = Field(min_length=3, max_length=300)
    anchor: str | None = Field(None, max_length=300)
    suggested_name: str | None = Field(None, max_length=120)
    expect_claim_id: int | None = None
    note: str = Field(min_length=1, max_length=500)
    verdict: str | None = None  # 占位：提交接口对没有"是/不是"的选项会填一个

MODELS["drug_link"] = DrugLinkIn


class NotDrugIn(BaseModel):
    """是不是药名（M69 第二段 R7）：只带对象；答案在 choice（is_drug / not_drug / unsure / insufficient），不是药名的小类在 reason_code。"""
    model_config = ConfigDict(extra="forbid")
    drug: str = Field(min_length=3, max_length=300)
    expect_claim_id: int | None = None
    note: str = Field(min_length=1, max_length=500)
    verdict: str | None = None  # 占位，同上

MODELS["not_drug_name"] = NotDrugIn

subs = APIRouter(prefix="/api/judgments/submissions", tags=["submissions"])
labels = APIRouter(prefix="/api/labels", tags=["labels"])
evidence = APIRouter(prefix="/api/judgments", tags=["evidence"])
assign = APIRouter(prefix="/api/assignments", tags=["assignments"])


class SubmitIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str = Field(pattern="^(country|same_drug|same_company|drug_link|not_drug_name)$")
    payload: dict
    object_id: str | None = Field(None, max_length=300)
    other_id: str | None = Field(None, max_length=300)
    submitter: str = Field(pattern=ACCOUNT)
    group_id: str = Field(pattern=ACCOUNT)
    note: str = Field(min_length=1, max_length=500)
    expect_claim_id: int | None = None
    choice: str | None = Field(None, pattern="^(unsure|not_drug|none_of_these|insufficient|is_drug)$")  # 空＝是/不是；is_drug 只给"是不是药名"
    reason_code: str | None = Field(None, max_length=40)
    seconds: int | None = Field(None, ge=0, le=86400)
    source_opened: list[str] = Field(default_factory=list, max_length=30)  # 点开过的出处网址
    pick_shown: bool = False  # 人选完后看到了程序初判
    disagree_note: str | None = Field(None, max_length=500)  # 和初判不一致时的说明


class ApproveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decided_by: str = Field(pattern=ACCOUNT)


class RejectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decided_by: str = Field(pattern=ACCOUNT)
    reason: str = Field(min_length=1, max_length=500)


class LabelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    labeler: str = Field(pattern=ACCOUNT)
    group_id: str = Field(pattern=ACCOUNT)
    answer: str = Field(pattern="^(same|different|unsure|not_drug)$")
    note: str = Field("", max_length=500)
    seconds: int | None = Field(None, ge=0, le=86400)


class DecideIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decided_by: str = Field(pattern=ACCOUNT)
    answer: str = Field(pattern="^(same|different|unsure|not_drug)$")


def _run(fn, **kw):
    try:
        return fn(**kw)
    except S.ReviewError as exc:
        raise HTTPException(exc.status, {"error": exc.code, "message": exc.message}) from None
    except Exception:  # noqa: BLE001 -- 不把连接串或异常文字回给调用者
        raise HTTPException(503, "暂时写不了，没有改动") from None


@subs.post("")
def submit(body: SubmitIn, _: str = Depends(require_admin)):
    try:  # payload 按那一种判断的入参检查（含必填备注；payload 没写备注就用提交的 note）
        shown = {**body.payload, "note": body.payload.get("note") or body.note}
        if body.choice and body.kind != "country":  # 没有"是/不是"的结论：只检查对象写法，结论位置填占位
            shown = {**shown, "verdict": "different"}
        payload = MODELS[body.kind].model_validate(shown).model_dump()
        if body.choice and body.kind != "country":
            payload["verdict"] = None
    except ValidationError as exc:
        raise HTTPException(422, "payload 不合格：" + "; ".join(f"{'.'.join(map(str, e['loc']))} {e['type']}" for e in exc.errors())) from None
    return _run(S.submit, kind=body.kind, payload=payload, object_id=body.object_id, other_id=body.other_id, submitter=body.submitter,
                group_id=body.group_id, note=body.note, expect_claim_id=body.expect_claim_id,
                choice=body.choice, reason_code=body.reason_code, seconds=body.seconds,
                source_opened=body.source_opened, pick_shown=body.pick_shown, disagree_note=body.disagree_note)


@subs.get("")
def list_subs(group_id: str | None = Query(None, pattern=ACCOUNT), submitter: str | None = Query(None, pattern=ACCOUNT),
              status: str | None = Query(None, pattern="^(pending_teacher|approved|rejected)$"), limit: int = Query(500, ge=1, le=2000),
              offset: int = Query(0, ge=0)):
    """一页最多 2000 条；回里 total、remaining、next_offset 说清楚还有多少没给（T1-03）。"""
    return _run(S.list_submissions, group_id=group_id, submitter=submitter, status=status, limit=limit, offset=offset)


@subs.post("/{sid}/approve")
def approve(sid: int, body: ApproveIn, _: str = Depends(require_admin)):
    return _run(S.approve, sid=sid, decided_by=body.decided_by)


@subs.post("/{sid}/reject")
def reject(sid: int, body: RejectIn, _: str = Depends(require_admin)):
    return _run(S.reject, sid=sid, decided_by=body.decided_by, reason=body.reason)


@evidence.get("/evidence")
def evidence_of(a: str = Query(..., min_length=3, max_length=300), b: str | None = Query(None, min_length=3, max_length=300)):
    """写法出现在哪些试验：每个对象总数加前三个（登记号、申办方、病、期、登记里的原话）。读口不要口令。"""
    from core_engine import evidence as E

    return _run(E.for_refs, refs=[x for x in (a, b) if x])


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(max_length=700)
    object_id: str = Field(max_length=300)
    other_id: str | None = Field(None, max_length=300)


class ClaimIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task: str = Field(pattern="^(judgment|label)$")
    assignee: str = Field(pattern=ACCOUNT)
    group_id: str = Field(pattern=ACCOUNT)
    want: int = Field(ge=0, le=50)
    candidates: list[Candidate] = Field(max_length=500)


@assign.post("/claim")
def claim(body: ClaimIn, _: str = Depends(require_admin)):
    """按候选的顺序给这个人分条：每条最多两个人。"""
    return _run(S.claim, task=body.task, assignee=body.assignee, group_id=body.group_id, want=body.want,
                candidates=[c.model_dump() for c in body.candidates])


@assign.get("")
def assigned(task: str = Query(pattern="^(judgment|label)$"), assignee: str = Query(pattern=ACCOUNT)):
    return _run(S.assigned, task=task, assignee=assignee)


@evidence.get("/panel")
def panel_of(kind: str = Query(pattern="^(country|same_drug|same_company|drug_link|not_drug_name)$"), a: str = Query(..., min_length=3, max_length=300),
             b: str | None = Query(None, min_length=3, max_length=300)):
    """判之前的依据面板（不含程序初判）。第一步有国别、同药（a、b）、认药（a）；其他类别返回 unsupported。内网读口。"""
    from core_engine import evidence_panels as P

    if kind == "same_drug" and not b:
        raise HTTPException(422, "same_drug 要 a 和 b 两个对象")

    return _run(P.panel, kind=kind, a=a, b=b)


@evidence.get("/initial")
def initial_of(kind: str = Query(pattern="^(country|same_drug|same_company|drug_link|not_drug_name)$"), a: str = Query(..., min_length=3, max_length=300),
               b: str | None = Query(None, min_length=3, max_length=300), answer: str | None = Query(None, max_length=20)):
    """程序初判：人选完才取；answer 是人选的国家代码（同药是 verdict，same 算一致），回里带 differs。内网读口。"""
    from core_engine import evidence_panels as P

    return _run(P.initial, kind=kind, a=a, b=b, answer=answer)


@evidence.get("/reasons")
def reasons():
    return S.reasons()


@evidence.get("/teacher-batch")
def teacher_batch():
    """只给老师判的 36 条（M69 第二段 Q1）：名单、每条的状态（对、错、拿不准、等老师过、没判），36 条都对才可以整类转自动连。内网读口。"""
    return _run(S.teacher_batch_status)


@labels.get("/{item_id}/evidence")
def item_evidence(item_id: int):
    return _run(S.item_evidence_by_id, item_id=item_id)


@labels.post("/items/refresh")
def refresh(_: str = Depends(require_admin)):
    return _run(S.refresh_items)


@labels.get("/next")
def next_item(labeler: str = Query(pattern=ACCOUNT), group_id: str = Query(pattern=ACCOUNT)):
    return _run(S.next_item, labeler=labeler, group_id=group_id)


@labels.get("")
def list_labels(group_id: str | None = Query(None, pattern=ACCOUNT), labeler: str | None = Query(None, pattern=ACCOUNT),
                limit: int = Query(1000, ge=1, le=5000), offset: int = Query(0, ge=0)):
    return _run(S.list_labels, group_id=group_id, labeler=labeler, limit=limit, offset=offset)


@labels.get("/disputes")
def disputes(group_id: str | None = Query(None, pattern=ACCOUNT), limit: int = Query(1000, ge=1, le=5000), offset: int = Query(0, ge=0)):
    return _run(S.disputes, group_id=group_id, limit=limit, offset=offset)


@labels.post("/{item_id}")
def answer(item_id: int, body: LabelIn, _: str = Depends(require_admin)):
    return _run(S.answer, item_id=item_id, **body.model_dump())


@labels.post("/{item_id}/decide")
def decide(item_id: int, body: DecideIn, _: str = Depends(require_admin)):
    return _run(S.decide, item_id=item_id, **body.model_dump())


@evidence.get("/drug-link")
def drug_link_rows(objects: str = Query(..., min_length=3, max_length=6000)):
    """认药一页的题：每个写法（代表药对象）的候选（最多 5 个，带来源和候选卡）、写法一边的依据、同写法另外几个跟着连、理由里程序算得出不成立的。
    内网读口，给雷达后端一次取一页（最多 20 个）；问多了只答前 20 个，没答的列在 not_answered、个数在 remaining（T1-03：不再悄悄只答前 20 个）。"""
    from core_engine import drug_link_view as D
    from core_engine import judgments as J

    asked = [x for x in objects.split(",") if x]
    ids, rest = asked[:DRUG_LINK_PAGE], asked[DRUG_LINK_PAGE:]

    def run(engine=None):
        from db.session import get_engine

        out = []
        with (engine or get_engine()).connect() as conn:
            for oid in ids:
                v = D.view(conn, oid)
                cands = [{**c, "reasons_allowed": D.reasons_allowed(v["name"], c)} for c in v["candidates"]]
                out.append({"object_id": oid, "name": v["name"], "ok": v["ok"], "candidates": cands, "spelling_side": v["spelling_side"],
                            "follow_n": len(J.spelling_followers(conn, oid, {}))})
        return {"rows": out, "remaining": len(rest), "not_answered": rest}

    return _run(run)


DRUG_LINK_PAGE = 20  # 认药题一次最多答 20 个（每个现算候选，慢）
