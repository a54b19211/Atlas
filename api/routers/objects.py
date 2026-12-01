"""对象和说法的接口（S1）。写（sync-trials、sync-applications）要管理员口令；读和其他只读路由一样不要口令（内网）。"""
import re

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from api.admin_auth import require_admin
from core_engine import applications, listed, objects, programs, regulatory

router = APIRouter(prefix="/api/objects", tags=["objects"])


class SyncIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_ids: list[str] = Field(min_length=1, max_length=100)


@router.post("/sync-trials")
def sync_trials(body: SyncIn, _: str = Depends(require_admin)):
    return objects.sync_trials(body.version_ids)


@router.post("/sync-applications")
def sync_applications(body: SyncIn, _: str = Depends(require_admin)):
    try:
        return applications.sync_versions(body.version_ids)
    except applications.RulesMissing:
        raise HTTPException(409, "ontology/applications.json 里的 implied_full_load_until 还没填")


@router.post("/sync-regulatory")
def sync_regulatory(body: SyncIn, _: str = Depends(require_admin)):
    return regulatory.sync_versions(body.version_ids)


@router.get("/trials/{nct}")
def trial(nct: str):
    out = objects.get_trial(nct)
    if not out:
        raise HTTPException(404, "没有这个试验")
    return out


@router.get("/trials/{nct}/first-phase3")
def first_phase3(nct: str):
    """M11-R6：药 × 适应症"疑似首个三期"。30 天内有说法就返回它，没有就现查（会联网问官方登记库、追加一条说法）。"""
    if not re.fullmatch(r"NCT\d{8}", nct.strip().upper()):
        raise HTTPException(422, "登记号格式不对")
    try:
        return programs.first_phase3_of(nct)
    except programs.NoSuchTrial:
        raise HTTPException(404, "没有这个试验")
    except programs.OfficialUnreachable:
        raise HTTPException(502, "official_unreachable")


@router.get("/applications")
def applications_list(since: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"), apply_type: str | None = None,
                      drug_type: str | None = None):
    return {"applications": applications.list_applications(since, apply_type, drug_type)}


@router.get("/applications/quarterly")
def applications_quarterly(kind: str = Query(..., pattern="^(accept|implied)$")):
    return applications.quarterly(kind)


@router.get("/regulatory")
def regulatory_list(list: str | None = Query(None, pattern="^(btd|priority|data_protection|conditional|fda_crl)$"),
                    since: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$")):
    return {"regulatory": regulatory.list_regulatory(list, since)}


@router.get("/drugs/{object_id}/regulatory")
def drug_regulatory(object_id: str):
    return {"regulatory": regulatory.of_drug(object_id)}


@router.get("/applications/{accept_no}/regulatory")
def application_regulatory(accept_no: str):
    return {"regulatory": regulatory.of_application(accept_no)}


@router.get("/orgs/{object_id}/timeline")
def org_timeline(object_id: str):
    out = objects.org_timeline(object_id)
    if not out:
        raise HTTPException(404, "没有这个机构")
    return out


@router.get("/listed-pharma")
def listed_pharma():
    """M46：上市药企名单（ontology/listed_pharma.json，人写）加算出来的对机构对象；只读。"""
    try:
        return listed.listed_pharma()
    except listed.ListedInvalid as exc:
        raise HTTPException(500, f"listed_invalid: {exc}")
