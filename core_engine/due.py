"""到期表（M8）：最近一份 ok 的普查快照里，主要完成日期已过却还开着的试验（overdue），和未来四周到期的试验（upcoming）。

不落表，每次现算。时限读 ontology/ladders.json 的 trial_primary_completion。只读 atlas_census_members、atlas_sponsors。
申办方国家照 7.0 第 17 条（M7-R5）：有复核国家用复核国家，否则用模型判的国家。"""
import calendar
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import bindparam, text

from core_engine import provenance

LADDER_FILE = Path(__file__).resolve().parents[1] / "ontology" / "ladders.json"
CENSUS_ID = "cn_drug_trials"
WINDOWS = ("overdue", "upcoming")
DEFAULT_LIMIT = 2000
MAX_LIMIT = 20000
BEIJING = timezone(timedelta(hours=8))


class NoOkPull(Exception):
    """没有一份 ok 的普查快照。"""


def today_beijing() -> date:
    return datetime.now(BEIJING).date()


def load_ladders(path: Path = LADDER_FILE) -> dict:
    """读阶梯文件，返回 trial_primary_completion 那一段加 version。缺键就报错，不给默认值。"""
    doc = json.loads(path.read_text(encoding="utf-8"))
    cfg = dict(doc["trial_primary_completion"])
    for key in ("open_statuses", "followup_statuses", "overdue_days", "upcoming_days"):
        if key not in cfg:
            raise KeyError(f"ladders.json: trial_primary_completion 缺 {key}")
    cfg["version"] = doc["version"]
    return cfg


def parse_due(value) -> date | None:
    """M8-R2 的日期：YYYY-MM-DD 原样，YYYY-MM 取当月最后一天；其他（只有年份、空、格式不对）不算。"""
    if not value:
        return None
    value = str(value)
    try:
        if len(value) == 10:
            return date.fromisoformat(value)
        if len(value) == 7:
            year, month = int(value[:4]), int(value[5:7])
            if value[4] != "-":
                return None
            return date(year, month, calendar.monthrange(year, month)[1])
    except ValueError:
        return None
    return None


def _jiangsu(states) -> bool:
    return any("jiangsu" in str(s).lower() for s in states or [])


def _item(row, due: date, as_of: date, window: str, cfg: dict) -> dict:
    last = row["last_update_posted"]
    return {
        "nct": row["nct"], "title": row["title"], "status": row["status"], "phases": row["phases"],
        "lead_sponsor": row["lead_sponsor"], "lead_class": row["lead_class"], "collaborators": row["collaborators"],
        "sponsor_country": row["reviewed_country"] or row["country"],  # 7.0 第 17 条
        "needs_review": row["needs_review"],  # 申办方表里没有这个名：null
        "allocation": row["allocation"], "enrollment": row["enrollment"],
        "due_date": due.isoformat(),
        "overdue_days": (as_of - due).days if window == "overdue" else None,
        "kind": "open_recruiting" if row["status"] in cfg["open_statuses"] else "followup_overdue",
        "update_kind": "never_updated" if last is None or last <= due else "updated_still_open",
        "last_update_posted": last.isoformat() if last else None,
        "jiangsu_site": _jiangsu(row["cn_states"]),
        # 出处：这一行出自普查盘（官方登记库的整批快照，pull_id 在外层），不是 Fabric 原件，没有原件版本号
        "version_id": None, "version_label": provenance.UNKNOWN,
    }


SQL = """
SELECT m.nct, m.title, m.status, m.phases, m.lead_sponsor, m.lead_class, m.collaborators, m.allocation, m.enrollment,
       m.primary_completion, m.last_update_posted, m.cn_states,
       s.reviewed_country, s.country, s.needs_review
FROM atlas_census_members m LEFT JOIN atlas_sponsors s ON s.name_norm = m.lead_sponsor_norm
WHERE m.pull_id = :pull AND m.primary_completion_type = 'ESTIMATED' AND m.status IN :statuses
  AND m.primary_completion ~ '^[0-9]{4}-[0-9]{2}'
  AND left(m.primary_completion, 7) BETWEEN :ym_from AND :ym_to
  AND (CAST(:phase AS text) IS NULL OR m.phases @> to_jsonb(CAST(:phase AS text)))
  AND (CAST(:lead_class AS text) IS NULL OR m.lead_class = :lead_class)
LIMIT 200000
"""


def query_due(engine, as_of: date, window: str, phase: str | None = None, lead_class: str | None = None,
              limit: int = DEFAULT_LIMIT) -> dict:
    """M8-R5。返回 {as_of, pull_id, pull_finished_at, count, truncated, items}。count 是符合条件的总数，items 最多 limit 条。"""
    if window not in WINDOWS:
        raise ValueError(f"window 只能是 {WINDOWS}")
    limit = max(1, min(int(limit), MAX_LIMIT))
    cfg = load_ladders()
    if window == "overdue":
        lo, hi = date.min, as_of - timedelta(days=cfg["overdue_days"])  # 到期日严格早于 hi
        ym_from, ym_to = "0000-00", f"{hi.year:04d}-{hi.month:02d}"
    else:
        lo, hi = as_of, as_of + timedelta(days=cfg["upcoming_days"])  # 含两端
        ym_from, ym_to = f"{lo.year:04d}-{lo.month:02d}", f"{hi.year:04d}-{hi.month:02d}"
    statuses = list(cfg["open_statuses"]) + list(cfg["followup_statuses"])
    with engine.connect() as conn:
        pull = conn.execute(text("SELECT pull_id, finished_at FROM atlas_census_pulls WHERE census_id = :c AND ok "
                                 "ORDER BY finished_at DESC, pull_id DESC LIMIT 1"), {"c": CENSUS_ID}).first()
        if pull is None:
            raise NoOkPull(CENSUS_ID)
        stmt = text(SQL).bindparams(bindparam("statuses", expanding=True))
        rows = conn.execute(stmt, {"pull": pull.pull_id, "statuses": statuses, "ym_from": ym_from, "ym_to": ym_to,
                                   "phase": phase, "lead_class": lead_class}).mappings().all()
    found = []
    for row in rows:
        due = parse_due(row["primary_completion"])
        if due is None:
            continue
        if (window == "overdue" and due < hi) or (window == "upcoming" and lo <= due <= hi):
            found.append((due, row))
    found.sort(key=lambda pair: (pair[0], pair[1]["nct"]))
    items = [_item(row, due, as_of, window, cfg) for due, row in found[:limit]]
    return {"as_of": as_of.isoformat(), "pull_id": pull.pull_id,
            "pull_finished_at": pull.finished_at.isoformat() if pull.finished_at else None,
            "count": len(found), "truncated": len(found) > limit, "items": items,
            "version_unknown": provenance.unknown_count(items), "source_note": "每行出自普查盘（pull_id），不是 Fabric 原件，原件版本记为版本未知"}
