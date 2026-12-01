"""公网审核：学生提交的判断（先待老师过）和标注题。写口要管理员口令（同 judgments 的写口），读口不要（内网）。
账号只用 public_id（如 u7f3a21），这里不收、不存人名。逻辑见 core_engine/submissions.py。"""
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from api.admin_auth import require_admin
from api.routers.judgments import CountryIn, SameCompanyIn, SameDrugIn
from core_engine import submissions as S

ACCOUNT = r"^[A-Za-z0-9_-]{2,40}$"  # 账号编号；中文人名过不了这条
MODELS = {"country": CountryIn, "same_drug": SameDrugIn, "same_company": SameCompanyIn}

subs = APIRouter(prefix="/api/judgments/submissions", tags=["submissions"])
labels = APIRouter(prefix="/api/labels", tags=["labels"])


class SubmitIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str = Field(pattern="^(country|same_drug|same_company)$")
    payload: dict
    object_id: str | None = Field(None, max_length=300)
    other_id: str | None = Field(None, max_length=300)
    submitter: str = Field(pattern=ACCOUNT)
    group_id: str = Field(pattern=ACCOUNT)
    note: str = Field(min_length=1, max_length=500)
    expect_claim_id: int | None = None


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
    answer: str = Field(pattern="^(same|different|unsure)$")
    note: str = Field("", max_length=500)


class DecideIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decided_by: str = Field(pattern=ACCOUNT)
    answer: str = Field(pattern="^(same|different|unsure)$")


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
        payload = MODELS[body.kind].model_validate({**body.payload, "note": body.payload.get("note") or body.note}).model_dump()
    except ValidationError as exc:
        raise HTTPException(422, "payload 不合格：" + "; ".join(f"{'.'.join(map(str, e['loc']))} {e['type']}" for e in exc.errors())) from None
    return _run(S.submit, kind=body.kind, payload=payload, object_id=body.object_id, other_id=body.other_id, submitter=body.submitter,
                group_id=body.group_id, note=body.note, expect_claim_id=body.expect_claim_id)


@subs.get("")
def list_subs(group_id: str | None = Query(None, pattern=ACCOUNT), submitter: str | None = Query(None, pattern=ACCOUNT),
              status: str | None = Query(None, pattern="^(pending_teacher|approved|rejected)$"), limit: int = Query(500, ge=1, le=2000)):
    return _run(S.list_submissions, group_id=group_id, submitter=submitter, status=status, limit=limit)


@subs.post("/{sid}/approve")
def approve(sid: int, body: ApproveIn, _: str = Depends(require_admin)):
    return _run(S.approve, sid=sid, decided_by=body.decided_by)


@subs.post("/{sid}/reject")
def reject(sid: int, body: RejectIn, _: str = Depends(require_admin)):
    return _run(S.reject, sid=sid, decided_by=body.decided_by, reason=body.reason)


@labels.post("/items/refresh")
def refresh(_: str = Depends(require_admin)):
    return _run(S.refresh_items)


@labels.get("/next")
def next_item(labeler: str = Query(pattern=ACCOUNT), group_id: str = Query(pattern=ACCOUNT)):
    return _run(S.next_item, labeler=labeler, group_id=group_id)


@labels.get("")
def list_labels(group_id: str | None = Query(None, pattern=ACCOUNT), labeler: str | None = Query(None, pattern=ACCOUNT),
                limit: int = Query(1000, ge=1, le=5000)):
    return _run(S.list_labels, group_id=group_id, labeler=labeler, limit=limit)


@labels.get("/disputes")
def disputes(group_id: str | None = Query(None, pattern=ACCOUNT)):
    return _run(S.disputes, group_id=group_id)


@labels.post("/{item_id}")
def answer(item_id: int, body: LabelIn, _: str = Depends(require_admin)):
    return _run(S.answer, item_id=item_id, **body.model_dump())


@labels.post("/{item_id}/decide")
def decide(item_id: int, body: DecideIn, _: str = Depends(require_admin)):
    return _run(S.decide, item_id=item_id, **body.model_dump())
