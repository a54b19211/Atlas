"""对象和说法的接口（S1）。写（sync-trials、sync-applications）要管理员口令；读和其他只读路由一样不要口令（内网）。"""
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from api.admin_auth import require_admin
from core_engine import applications, objects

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


@router.get("/trials/{nct}")
def trial(nct: str):
    out = objects.get_trial(nct)
    if not out:
        raise HTTPException(404, "没有这个试验")
    return out


@router.get("/applications")
def applications_list(since: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"), apply_type: str | None = None,
                      drug_type: str | None = None):
    return {"applications": applications.list_applications(since, apply_type, drug_type)}


@router.get("/applications/quarterly")
def applications_quarterly(kind: str = Query(..., pattern="^(accept|implied)$")):
    return applications.quarterly(kind)


@router.get("/orgs/{object_id}/timeline")
def org_timeline(object_id: str):
    out = objects.org_timeline(object_id)
    if not out:
        raise HTTPException(404, "没有这个机构")
    return out
