"""对象和说法的接口（S1）。写（sync-trials、sync-applications）要管理员口令；读和其他只读路由一样不要口令（内网）。"""
import re

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from api.admin_auth import require_admin
from config.settings import APP
from core_engine import applications, listed, objects, programs, provenance, regulatory

router = APIRouter(prefix="/api/objects", tags=["objects"])


def _with_unknown(key: str, rows: list[dict]) -> dict:
    """清单加一个数：几行的原件版本是"版本未知"（每行另有 version_id / version_label）。"""
    return {key: rows, "version_unknown": provenance.unknown_count(rows), "unknown_label": provenance.UNKNOWN}


class SyncIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_ids: list[str] = Field(min_length=1, max_length=100)


@router.post("/sync-trials")
def sync_trials(body: SyncIn, _: str = Depends(require_admin)):
    return objects.sync_trials(body.version_ids)


@router.post("/sync-applications")
def sync_applications(body: SyncIn, _: str = Depends(require_admin)):
    try:
        return applications.sync_versions(body.version_ids)
    except applications.RulesMissing:
        raise HTTPException(409, "ontology/applications.json 里的 implied_full_load_until 还没填")


@router.post("/sync-regulatory")
def sync_regulatory(body: SyncIn, _: str = Depends(require_admin)):
    return regulatory.sync_versions(body.version_ids)


@router.get("/trials/{nct}")
def trial(nct: str):
    out = objects.get_trial(nct)
    if not out:
        raise HTTPException(404, "没有这个试验")
    return out


@router.get("/trials/{nct}/first-phase3")
def first_phase3(nct: str):
    """M11-R6：药 × 适应症"疑似首个三期"。只读（ATLAS_QUERY_READONLY，默认开）：30 天内有说法就返回它（status 正常）；
    没有就回 503，detail 里 status 为"覆盖不全"、写明缺什么和补数命令，不联网、不写库。
    补数只走命令 `python -m core_engine.programs first-phase3`。开关关掉时恢复旧行为（现查、追加说法），只作回退。"""
    if not re.fullmatch(r"NCT\d{8}", nct.strip().upper()):
        raise HTTPException(422, "登记号格式不对")
    try:
        if APP.ATLAS_QUERY_READONLY:
            out = programs.first_phase3_cached(nct)
            if out["status"] != "正常":
                raise HTTPException(503, out)  # 非 2xx：调用方（雷达）记成"没查成"，不会当成"查过、不是首个"
            return out
        return programs.first_phase3_of(nct)
    except programs.NoSuchTrial:
        raise HTTPException(404, "没有这个试验")
    except programs.OfficialUnreachable:
        raise HTTPException(502, "official_unreachable")


@router.get("/applications")
def applications_list(since: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"), apply_type: str | None = None,
                      drug_type: str | None = None):
    return _with_unknown("applications", applications.list_applications(since, apply_type, drug_type))


@router.get("/applications/quarterly")
def applications_quarterly(kind: str = Query(..., pattern="^(accept|implied)$")):
    return applications.quarterly(kind)


@router.get("/regulatory")
def regulatory_list(list: str | None = Query(None, pattern="^(btd|priority|data_protection|conditional|fda_crl)$"),
                    since: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$")):
    return _with_unknown("regulatory", regulatory.list_regulatory(list, since))


@router.get("/drugs/{object_id}/regulatory")
def drug_regulatory(object_id: str):
    return _with_unknown("regulatory", regulatory.of_drug(object_id))


@router.get("/applications/{accept_no}/regulatory")
def application_regulatory(accept_no: str):
    return _with_unknown("regulatory", regulatory.of_application(accept_no))


@router.get("/orgs/{object_id}/timeline")
def org_timeline(object_id: str):
    out = objects.org_timeline(object_id)
    if not out:
        raise HTTPException(404, "没有这个机构")
    return out


@router.get("/listed-pharma")
def listed_pharma():
    """M46：上市药企名单（ontology/listed_pharma.json，人写）加算出来的对机构对象；只读。"""
    try:
        return listed.listed_pharma()
    except listed.ListedInvalid as exc:
        raise HTTPException(500, f"listed_invalid: {exc}")
