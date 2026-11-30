"""赛道和测量表的接口（M14）。只读，和其他只读路由一样不要口令（内网）。"""
import re

from fastapi import APIRouter, HTTPException, Query

from core_engine import measures

router = APIRouter(prefix="/api/tracks", tags=["tracks"])
PERIOD = re.compile(r"^\d{4}Q[1-4]$")


def _known(track_id: str) -> None:
    if track_id not in {t["id"] for t in measures.load_tracks()["tracks"]}:
        raise HTTPException(404, "no_such_track")


@router.get("")
def tracks():
    return {"tracks": measures.list_tracks()}


@router.get("/{track_id}/series")
def series(track_id: str, measure: str = "sponsors", start: str = Query(measures.FIRST_PERIOD, alias="from")):
    if measure not in measures.MEASURES:
        raise HTTPException(400, "bad_measure")
    if not PERIOD.match(start):
        raise HTTPException(400, "bad_from")
    _known(track_id)
    result = measures.series(track_id, measure, start)
    if result is None:
        raise HTTPException(404, "no_measures")
    return result


@router.get("/{track_id}/members")
def members(track_id: str, period: str):
    if not PERIOD.match(period):
        raise HTTPException(400, "bad_period")
    _known(track_id)
    result = measures.members_of(track_id, period)
    if result is None:
        raise HTTPException(404, "no_measures")
    return result
