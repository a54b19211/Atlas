"""属地的查询口（M32-R2）。只读，和其他只读路由一样不要口令（内网）。"""
from fastapi import APIRouter, HTTPException, Query

from core_engine import regions

router = APIRouter(prefix="/api/regions", tags=["regions"])


@router.get("/sponsor")
def sponsor(name: str = Query(..., min_length=1)):
    """一个登记名在属地表里的那一行；不在范围内（不是中国企业申办方）或没有这个名，返回 404。"""
    row = regions.get_sponsor_region(name)
    if not row:
        raise HTTPException(404, "属地表里没有这个名字")
    return row
