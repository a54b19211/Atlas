"""全球药物试验的只读接口（M53）。和其他只读路由一样不要口令（内网）。"""
from fastapi import APIRouter, HTTPException

from core_engine import global_trials

router = APIRouter(prefix="/api/global-trials", tags=["global-trials"])


@router.get("/summary")
def summary():
    return {**global_trials.summary(_engine()), "runs": global_trials.recent_runs(_engine())}


@router.get("/{nct}")
def one(nct: str):
    out = global_trials.get_global_trial(nct)
    if out is None:
        raise HTTPException(status_code=404, detail="not_in_global_trials")
    return out


def _engine():
    from db.session import get_engine

    return get_engine()
