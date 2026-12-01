"""普查盘快照和申办方的接口（M6、M7）。只读，和其他只读路由一样不要口令（内网）。"""
from fastapi import APIRouter, HTTPException, Query

from core_engine import census, fda_company

router = APIRouter(prefix="/api/census", tags=["census"])


@router.get("/pulls")
def pulls(census_id: str | None = None, limit: int = Query(20, ge=1, le=100)):
    return {"pulls": census.list_pulls(census_id, limit)}


@router.get("/sponsors")
def sponsors(country: str | None = None, needs_review: bool | None = None):
    return {"sponsors": census.list_sponsors(country or None, needs_review)}


@router.get("/company-countries")
def company_countries(name: list[str] = Query(...)):
    """M23：美国药监局信函和召回里的公司国别（缓存里的模型答案；有复核的用复核）。一次最多 100 个名，查不到的不返回。"""
    if len(name) > 100:
        raise HTTPException(422, "一次最多 100 个名")
    return {"countries": fda_company.lookup_countries(name)}
