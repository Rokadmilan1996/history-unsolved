"""Decide whether this run should make a video.

GitHub often starts scheduled runs hours late, and sometimes skips them. So the workflow
starts every hour, and this script checks the planned times itself:
  - a planned time that has passed and has no finished video yet  -> make one now
  - the newest planned time already has its video                  -> skip (a few seconds)
  - a planned time failed 3 times                                  -> give up on it
  - planned times older than the catch-up window are not made late

  python gate.py check        -> writes MODE=short / long / skip to $GITHUB_ENV
  python gate.py done short   -> remembers that a short video was finished now
State lives in schedule_state.json (committed by the workflow).
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

STATE = Path(__file__).resolve().parent / "schedule_state.json"

# weekday: None = every day, 5 = Saturday.  Times are UTC (Dubai = UTC+4).
PLANS = {
    # three long videos a week: Sat, Mon, Wed 20:13 UTC (12:13 AM Dubai); may be made up to 30 h late
    # (times changed 18 Dec 2026 to match the audience heat map: viewers peak 2-6 AM Dubai, then 7 PM-midnight)
    "long": {"slots": [(5, 20, 13), (0, 20, 13), (2, 20, 13)], "window_h": 30, "min_gap_h": 0, "max_tries": 3},
    # two Shorts a day: 15:13 and 21:13 UTC (7:13 PM and 1:13 AM Dubai)
    "short": {"slots": [(None, 15, 13), (None, 21, 13)], "window_h": 6, "min_gap_h": 3, "max_tries": 3},
}
# planned times before this moment belong to the old timetable and are never made up
SLOTS_FROM = datetime(2026, 12, 18, 3, 30, tzinfo=timezone.utc)
ORDER = ["long", "short"]          # if both are due, the long video goes first
KEEP = 60                          # remember this many times per list


def now_utc():
    fake = os.getenv("GATE_NOW")    # for tests only
    return datetime.fromisoformat(fake) if fake else datetime.now(timezone.utc)


def load():
    try:
        data = json.loads(STATE.read_text())
    except Exception:
        data = {}
    for mode in PLANS:
        data.setdefault(mode, {}).setdefault("done", [])
        data[mode].setdefault("tried", [])
    return data


def save(data):
    for mode in data:
        for key in ("done", "tried"):
            data[mode][key] = data[mode].get(key, [])[-KEEP:]
    STATE.write_text(json.dumps(data, indent=1) + "\n")


def planned_times(now, slots, days_back=2):
    out = []
    for d in range(days_back, -1, -1):
        day = (now - timedelta(days=d)).date()
        for weekday, hour, minute in slots:
            t = datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc)
            if (weekday is None or t.weekday() == weekday) and SLOTS_FROM <= t <= now:
                out.append(t)
    return sorted(out)


def decide(now, plan, done, tried):
    done = [datetime.fromisoformat(x) for x in done]
    tried = [datetime.fromisoformat(x) for x in tried]
    for slot in reversed(planned_times(now, plan["slots"])):      # newest planned time first
        if now - slot > timedelta(hours=plan["window_h"]):
            break
        label = slot.strftime("%a %H:%M UTC")
        if any(d >= slot for d in done):
            return False, f"{label} already has its video"
        if sum(1 for t in tried if t >= slot) >= plan["max_tries"]:
            return False, f"{label} failed {plan['max_tries']} times, waiting for the next planned time"
        if done and now - max(done) < timedelta(hours=plan["min_gap_h"]):
            return False, f"{label} is due, but the last video was less than {plan['min_gap_h']} h ago"
        return True, f"{label} is due"
    return False, "nothing planned right now"


def write_env(name, value):
    path = os.getenv("GITHUB_ENV")
    if path:
        with open(path, "a") as f:
            f.write(f"{name}={value}\n")


def check():
    now = now_utc()
    data = load()
    mode = "skip"
    for m in ORDER:
        due, why = decide(now, PLANS[m], data[m]["done"], data[m]["tried"])
        print(f"{m}: {why}")
        if due:
            mode = m
            data[m]["tried"].append(now.isoformat())
            save(data)
            break
    print(f"MODE={mode}")
    write_env("MODE", mode)
    return mode


def done(mode):
    data = load()
    data.setdefault(mode, {"done": [], "tried": []})["done"].append(now_utc().isoformat())
    save(data)
    print(f"remembered: {mode} video finished")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd == "check":
        check()
    elif cmd == "done" and len(sys.argv) > 2:
        done(sys.argv[2])
    else:
        sys.exit(__doc__)
