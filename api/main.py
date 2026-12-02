# -*- coding: utf-8 -*-
"""FastAPI 应用入口"""
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from api.routers import documents, extraction, review, weknora, agent, pull, objects, census, due, inventory, tracks, global_trials, graph, regions, object_page, judgments, judgment_review
from core_engine.exception_logger import ExceptionLogger

app = FastAPI(
    title="Atlas 图谱审核后台 API",
    description="医药知识图谱：抽取、消歧、审核",
    version="1.0.0",
)


@app.on_event("startup")
def _register_review_listeners():
    """API 重启时 Worker 可能仍在执行，不能清理队列或重置任务。"""
    import db.review_listeners  # noqa: F401

# ── CORS（前端本地开发需要）──────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:3000", "*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── 路由注册 ────────────────────────────────────────────────────────────
app.include_router(documents.router)
app.include_router(extraction.router)
app.include_router(review.router)
app.include_router(weknora.router)
app.include_router(agent.router)
app.include_router(pull.router)
app.include_router(objects.router)
app.include_router(census.router)
app.include_router(due.router)
app.include_router(inventory.router)
app.include_router(tracks.router)
app.include_router(global_trials.router)
app.include_router(graph.router)
app.include_router(regions.router)
app.include_router(object_page.router)
app.include_router(judgments.router)
app.include_router(judgment_review.subs)
app.include_router(judgment_review.labels)
app.include_router(judgment_review.evidence)
app.include_router(judgment_review.assign)


# ── 统一错误处理 ────────────────────────────────────────────────────────
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    ExceptionLogger.log(f"[API] 未处理异常 url={request.url}")
    return JSONResponse(
        status_code=500,
        content={"error": str(exc), "code": 500},
    )


@app.get("/health")
def health():
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("api.main:app", host="0.0.0.0", port=8000, reload=True)
