"""Conservative local count of Helium summary attempts, including failures."""

import json
import os
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo


BUDGET_FILE = Path(".mer-summary-budget.json")
DAILY_SUMMARY_LIMIT = 15  # Leave 5 of the project's 20 requests for decisions.


def _quota_day() -> str:
    return datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()


def reserve_helium_summary() -> bool:
    """Reserve before any API work. Actions serializes runs on the same branch."""
    if os.getenv("SUMMARY_BUDGET_UNAVAILABLE") == "true":
        return False
    day = _quota_day()
    try:
        used = 0
        if BUDGET_FILE.exists():
            saved = json.loads(BUDGET_FILE.read_text(encoding="utf-8"))
            if not isinstance(saved, dict) or not isinstance(saved.get("day"), str):
                return False
            if date.fromisoformat(saved["day"]) > date.fromisoformat(day):
                return False
            if saved["day"] == day:
                used = saved.get("attempts")
                if type(used) is not int or not 0 <= used < DAILY_SUMMARY_LIMIT:
                    return False
        temp = BUDGET_FILE.with_suffix(".json.tmp")
        temp.write_text(json.dumps({"day": day, "attempts": used + 1}), encoding="utf-8")
        temp.replace(BUDGET_FILE)
    except (ValueError, OSError) as exc:
        print(f"      Helium 요약 횟수 기록 오류: {type(exc).__name__}")
        return False
    print(f"      Helium 요약 요청 예약: {day} PT {used + 1}/{DAILY_SUMMARY_LIMIT}")
    return True
