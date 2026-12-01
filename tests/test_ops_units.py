"""M44：Atlas 每天的定时单元（只检查文件内容，不安装、不启用）。"""

from pathlib import Path

OPS = Path(__file__).resolve().parents[1] / "ops"


def read(name):
    return (OPS / name).read_text(encoding="utf-8")


def test_the_census_runs_every_day_at_0300_beijing():
    timer = read("atlas-census.timer")
    assert "OnCalendar=*-*-* 03:00:00 Asia/Shanghai" in timer and "Sun" not in timer.replace("Sundays", "")


def test_the_daily_sync_runs_applications_before_the_lists_at_0630_beijing():
    service, timer = read("atlas-daily.service"), read("atlas-daily.timer")
    assert "OnCalendar=*-*-* 06:30:00 Asia/Shanghai" in timer and "Unit=atlas-daily.service" in timer
    steps = [line for line in service.splitlines() if line.startswith("ExecStart")]
    assert [s.split()[-2] for s in steps] == ["core_engine.applications", "core_engine.regulatory"]
    assert all(s.startswith("ExecStart=/") for s in steps)  # no "-": a failed first step stops the second
    assert "atlas-pull" not in service
