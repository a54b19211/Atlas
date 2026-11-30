"""图的固定查询接口（M54-R8、R9）。只读，不要口令（内网）。雷达只经这里查图，不直连图数据库。
第 4 个查询（这个药在这个病上以前有没有三期）等 M11 定口径，现在返回 501。"""
from fastapi import APIRouter, HTTPException, Query

from core_engine import graph_query as gq
from db.session import get_engine

router = APIRouter(prefix="/api/graph", tags=["graph"])


def _run(fn, *args, **kwargs):
    try:
        return fn(get_engine(), *args, **kwargs)
    except gq.GraphUnavailable as e:
        raise HTTPException(503, f"图不可用或正在切换：{e}")
    except gq.NotFound as e:
        raise HTTPException(404, str(e))
    except gq.Ambiguous as e:
        raise HTTPException(409, {"message": "名字对上了不止一个药", "candidates": e.candidates})
    except gq.NotReady as e:
        raise HTTPException(501, str(e))


@router.get("/drugs/{ref}/peers")
def peers(ref: str, limit: int = Query(200, ge=1, le=1000), trial_limit: int = Query(20, ge=0, le=200)):
    return _run(gq.peers, ref, limit=limit, trial_limit=trial_limit)


@router.get("/orgs/{ref}/activity")
def org_activity(ref: str, limit: int = Query(200, ge=1, le=2000)):
    return _run(gq.org_activity, ref, limit=limit)


@router.get("/drugs/{ref}/timeline")
def timeline(ref: str, limit: int = Query(500, ge=1, le=5000)):
    return _run(gq.timeline, ref, limit=limit)


@router.get("/drugs/{ref}/phase3-history")
def phase3_history(ref: str, disease: str):
    return _run(lambda engine, *a, **k: gq.phase3_history())
