"""家底页的只读计数（M55-R5）：GET /api/inventory/counts。不要口令（内网，和其他只读路由一样）。"""
from fastapi import APIRouter, HTTPException

from core_engine import inventory

router = APIRouter(prefix="/api/inventory", tags=["inventory"])


@router.get("/counts")
def counts():
    try:
        return inventory.counts()
    except Exception:  # noqa: BLE001 -- 不把连接串或异常文字回给调用者
        raise HTTPException(503, "计数暂时取不到") from None
