"""家底页的只读计数（M55-R5）：GET /api/inventory/counts。不要口令（内网，和其他只读路由一样）。"""
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from core_engine import inventory

router = APIRouter(prefix="/api/inventory", tags=["inventory"])


@router.get("/counts")
def counts():
    try:
        return inventory.counts()
    except Exception:  # noqa: BLE001 -- 不把连接串或异常文字回给调用者
        raise HTTPException(503, "计数暂时取不到") from None


@router.get("/rows")
def rows(kind: str, after: str | None = None, predicates: Annotated[list[str], Query()] = ()):
    """小窗看表：一类对象（org、drug、trial、condition）的一页，按编号往后翻。只读。"""
    try:
        return inventory.rows(kind, after, tuple(predicates))
    except ValueError:
        raise HTTPException(422, "不认识的类别或说法") from None
    except Exception:  # noqa: BLE001
        raise HTTPException(503, "暂时取不到") from None
