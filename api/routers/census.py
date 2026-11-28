"""普查盘快照和申办方的接口（M6、M7）。只读，和其他只读路由一样不要口令（内网）。"""
from fastapi import APIRouter, Query

from core_engine import census

router = APIRouter(prefix="/api/census", tags=["census"])


@router.get("/pulls")
def pulls(census_id: str | None = None, limit: int = Query(20, ge=1, le=100)):
    return {"pulls": census.list_pulls(census_id, limit)}


@router.get("/sponsors")
def sponsors(country: str | None = None, needs_review: bool | None = None):
    return {"sponsors": census.list_sponsors(country or None, needs_review)}
