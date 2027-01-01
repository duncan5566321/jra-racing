#!/usr/bin/env python3
"""Decide whether the current scheduled run should execute (JST).

Target cadence (with workflow cron `*/20 * * * *`):
  - Race days (present in data/schedule/dates.json cal2026/cal2027):
      every 20 min (:00, :20, :40) during 08:00-18:59 JST, else every 1 hr.
  - Non-race days: every 1 hr (skip :20 and :40 ticks cleanly).
  - Manual workflow_dispatch: always run.
"""
import json
import os
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATES_JSON = ROOT / "data/schedule/dates.json"


def is_jra_race_day(dt_jst: datetime) -> bool:
    if not DATES_JSON.exists():
        return dt_jst.weekday() in (5, 6)  # fallback Sat/Sun
    pkg = json.loads(DATES_JSON.read_text(encoding="utf-8"))
    cal_key = f"cal{dt_jst.year}"
    cal = pkg.get(cal_key) or {}
    month_map = cal.get(str(dt_jst.month)) or {}
    venues = month_map.get(str(dt_jst.day)) or []
    return len(venues) > 0


def decide_run(now_jst: datetime, event: str, force: str, race_day: bool) -> tuple[bool, str]:
    in_active_hours = 8 <= now_jst.hour <= 18
    # Allow small GitHub Actions cron jitter around :00 (e.g. :50-:59 or :00-:14)
    is_top_of_hour = (now_jst.minute < 15) or (now_jst.minute >= 50)

    if event == "workflow_dispatch" or force != "auto":
        return True, f"manual/forced ({force})"
    if race_day and in_active_hours:
        return True, "race day active window (20m cadence)"
    if is_top_of_hour:
        return True, "hourly cadence"
    return False, "non-race window :20/:40 tick skipped (1h cadence)"


def main():
    event = os.environ.get("GITHUB_EVENT_NAME", "schedule")
    force = os.environ.get("FORCE_MODE", "auto")
    now_jst = datetime.now(JST)
    race_day = is_jra_race_day(now_jst)
    should_run, reason = decide_run(now_jst, event, force, race_day)

    print(f"JST: {now_jst.strftime('%Y-%m-%d %H:%M:%S')} | race_day={race_day} | should_run={should_run} | reason={reason}")

    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"should_run={'true' if should_run else 'false'}\n")
            f.write(f"is_race_day={'true' if race_day else 'false'}\n")
            f.write(f"jst_date={now_jst.strftime('%Y-%m-%d')}\n")
            f.write(f"jst_time={now_jst.strftime('%H:%M')}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
