"""对象和说法的接口（S1）。写（sync-trials）要管理员口令；读和其他只读路由一样不要口令（内网）。"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from api.admin_auth import require_admin
from core_engine import objects

router = APIRouter(prefix="/api/objects", tags=["objects"])


class SyncIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_ids: list[str] = Field(min_length=1, max_length=100)


@router.post("/sync-trials")
def sync_trials(body: SyncIn, _: str = Depends(require_admin)):
    return objects.sync_trials(body.version_ids)


@router.get("/trials/{nct}")
def trial(nct: str):
    out = objects.get_trial(nct)
    if not out:
        raise HTTPException(404, "没有这个试验")
    return out


@router.get("/orgs/{object_id}/timeline")
def org_timeline(object_id: str):
    out = objects.org_timeline(object_id)
    if not out:
        raise HTTPException(404, "没有这个机构")
    return out
