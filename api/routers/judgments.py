"""人的判断接口（M60）。写（country、same-drug、revoke）要管理员口令，X-Admin-User 写复核人（雷达把登录的人名转过来）；
读（pending、trail、impact、object）和其他只读路由一样不要口令（内网）。公网网关的白名单里没有这一组，公网打不通。"""
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from api.admin_auth import require_admin
from core_engine import companies, judgments

router = APIRouter(prefix="/api/judgments", tags=["judgments"])


class CountryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    org_id: str = Field(min_length=5, max_length=300)
    country: str = Field(min_length=2, max_length=2)
    province: str = Field("", max_length=40)
    city: str = Field("", max_length=40)
    note: str = Field(min_length=1, max_length=500)
    expect_claim_id: int | None = None


class SameDrugIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    drug_a: str = Field(min_length=5, max_length=300)
    drug_b: str = Field(min_length=5, max_length=300)
    verdict: str = Field(pattern="^(same|different)$")
    keep: str | None = Field(None, max_length=300)
    note: str = Field(min_length=1, max_length=500)
    expect_claim_id: int | None = None


class SameCompanyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    org_a: str = Field(min_length=5, max_length=300)
    org_b: str = Field(min_length=5, max_length=300)
    verdict: str = Field(pattern="^(same|different|subsidiary)$")
    keep: str | None = Field(None, max_length=300)
    parent: str | None = Field(None, max_length=300)
    note: str = Field(min_length=1, max_length=500)
    expect_claim_id: int | None = None


class LinkDrugIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    drug: str = Field(min_length=5, max_length=300)
    anchor: str = Field(min_length=3, max_length=300)  # skeleton:节点编号 / ncit:编号 / chembl:编号 / object:对象编号 / new
    note: str = Field(min_length=1, max_length=500)
    expect_claim_id: int | None = None


class RevokeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    judgment_id: int = Field(ge=1)
    note: str = Field(min_length=1, max_length=500)


def reviewer(admin_user: str = Depends(require_admin)) -> str:
    """复核人名：HTTP 头只能放 ASCII，雷达把人名按百分号编码转过来，这里还原（英文名编码前后一样）。"""
    return unquote(admin_user)[:100]


def _run(fn, **kw):
    try:
        return fn(**kw)
    except (judgments.JudgmentError, companies.CompanyError) as exc:
        raise HTTPException(409 if exc.code in ("changed", "not_latest", "already", "already_revoked", "cycle", "parent_child", "same_group") else 400,
                            {"error": exc.code, "message": exc.message}) from None
    except Exception:  # noqa: BLE001 -- 不把连接串或异常文字回给调用者
        raise HTTPException(503, "暂时写不了，没有改动") from None


@router.post("/country")
def country(body: CountryIn, by: str = Depends(reviewer)):
    return _run(judgments.apply, kind="country", by=by, **body.model_dump())


@router.post("/same-drug")
def same_drug(body: SameDrugIn, by: str = Depends(reviewer)):
    return _run(judgments.apply, kind="same_drug", by=by, **body.model_dump())


@router.post("/same-company")
def same_company(body: SameCompanyIn, by: str = Depends(reviewer)):
    return _run(judgments.apply, kind="same_company", by=by, **body.model_dump())


@router.post("/link-drug")
def link_drug(body: LinkDrugIn, by: str = Depends(reviewer)):
    return _run(judgments.apply, kind="link_drug", by=by, **body.model_dump())


@router.post("/revoke")
def revoke(body: RevokeIn, by: str = Depends(reviewer)):
    return _run(judgments.do_revoke, by=by, **body.model_dump())


@router.get("/pending")
def pending(kind: str | None = Query(None, pattern="^(country|same_drug|not_drug_name|same_company|drug_link)$"),
            audience: str | None = Query(None, pattern="^(student|teacher_only)$"),
            limit: int | None = Query(None, ge=1, le=100000), offset: int = Query(0, ge=0),
            bucket: str | None = Query(None, pattern="^(student_ready|teacher_only|teacher_ready|held_tier4|key43)$"),
            tier: int | None = Query(None, ge=0, le=4)):
    """给谁（audience）、哪种题（kind）在这里筛好；不给 limit 就是筛完的整张（一页上限 100,000 行）。回里 total、remaining、next_offset 说清楚还有多少没给。"""
    return _run(judgments.pending, kind=kind, audience=audience, limit=limit, offset=offset, bucket=bucket, tier=tier)


@router.get("/trail")
def trail(kind: str | None = Query(None, pattern="^(country|same_drug|same_company|link_drug|name_check)$"), by: str | None = Query(None, max_length=100),
          since: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"), cursor: int | None = Query(None, ge=1),
          limit: int = Query(50, ge=1, le=100)):
    return _run(judgments.trail, kind=kind, by=by, since=since, cursor=cursor, limit=limit)


@router.get("/impact/{kind}/{object_id:path}")
def impact(kind: str, object_id: str):
    if kind not in ("org", "drug"):
        raise HTTPException(404, "没有这一类")
    return _run(judgments.impact, kind=kind, object_id=object_id)


@router.get("/object/{object_id:path}")
def object_state(object_id: str):
    return _run(judgments.object_state, object_id=object_id)
