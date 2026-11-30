"""到期表接口（M8）。只读，和其他只读路由一样不要口令（内网）。"""
from datetime import date

from fastapi import APIRouter, HTTPException, Query

from core_engine import due
from db.session import get_engine

router = APIRouter(prefix="/api", tags=["due"])


@router.get("/due")
def get_due(window: str = Query(...), as_of: str | None = None, phase: str | None = None,
            lead_class: str | None = None, limit: int = Query(due.DEFAULT_LIMIT, ge=1, le=due.MAX_LIMIT)):
    if window not in due.WINDOWS:
        raise HTTPException(422, "window must be overdue or upcoming")
    try:
        day = date.fromisoformat(as_of) if as_of else due.today_beijing()
    except ValueError:
        raise HTTPException(422, "as_of must be a date, YYYY-MM-DD") from None
    try:
        return due.query_due(get_engine(), day, window, phase.upper() if phase else None,
                             lead_class.upper() if lead_class else None, limit)
    except due.NoOkPull:
        raise HTTPException(503, "no_ok_pull") from None
