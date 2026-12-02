"""对象页的只读接口（M59）：搜索、一个对象的全貌。不要口令（内网，和其他只读路由一样）。"""
from fastapi import APIRouter, HTTPException, Query

from core_engine import object_page

router = APIRouter(prefix="/api/object-page", tags=["object-page"])


@router.get("/search")
def search(q: str = Query("", max_length=100), limit: int = Query(20, ge=1, le=50),
           business_date: str | None = Query(None, max_length=10), known_date: str | None = Query(None, max_length=10)):
    """业务日、所知日阶段 1 只留位置：传历史日期回 status=history_closed（"这个历史口径还没开放"），不悄悄按今天给。"""
    try:
        if business_date or known_date:
            return object_page.search(q, limit, business_date=business_date, known_date=known_date)
        return object_page.search(q, limit)
    except Exception:  # noqa: BLE001 -- 不把连接串或异常文字回给调用者
        raise HTTPException(503, "暂时查不了") from None


@router.get("/object")
def object_(ref: str = Query(..., min_length=3, max_length=300), block: str | None = Query(None, pattern="^(own|about)$"), group: str | None = Query(None, max_length=20),
            cursor: int | None = Query(None, ge=1), limit: int = Query(20, ge=1, le=100)):
    try:
        out = object_page.page(ref, block, group, cursor, limit)
    except Exception:  # noqa: BLE001
        raise HTTPException(503, "暂时打不开") from None
    if out is None:
        raise HTTPException(404, "没有这个对象")
    return out
