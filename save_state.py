"""Save history.json + schedule_state.json to main, safely.

The old step did `git pull --rebase || true; git push`. If main had changed during the run
(for example a manual fix to schedule_state.json), the rebase could stop with a conflict,
the push failed and the run's "done" / used topic was lost -> the same slot could be made
again (a duplicate video).

This script instead: fetches the newest main, MERGES our lists into it (nothing is lost on
either side), commits and pushes, and retries a few times if the push is refused.

  python save_state.py "commit message"
"""
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HISTORY = "history.json"
STATE = "schedule_state.json"
KEEP_STATE = 60
KEEP_HISTORY = 1000
EXTRA_PATHS = ["docs/stories", "docs/sitemap.xml"]   # Web Story files made by this run


def collect_extra():
    """Read the Web Story files this run added or changed, so the hard reset below
    does not throw them away."""
    names = set()
    for args in (["diff", "--cached", "--name-only", "--"], ["diff", "--name-only", "--"],
                 ["ls-files", "--others", "--exclude-standard", "--"]):
        r = git(*args, *EXTRA_PATHS)
        names.update(n for n in r.stdout.splitlines() if n.strip())
    files = {}
    for n in sorted(names):
        f = ROOT / n
        if f.is_file():
            files[n] = f.read_bytes()
    return files


def restore_extra(files):
    for n, data in files.items():
        f = ROOT / n
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
    if files:
        git("add", *files)


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def read(name, default):
    try:
        return json.loads((ROOT / name).read_text())
    except Exception:
        return default


def _when(x):
    try:
        return datetime.fromisoformat(x)
    except Exception:
        return datetime.min.replace(tzinfo=None)


def merge_history(theirs, ours):
    out = list(theirs) if isinstance(theirs, list) else []
    seen = {json.dumps(x) for x in out}
    for x in ours if isinstance(ours, list) else []:
        if json.dumps(x) not in seen:
            out.append(x)
            seen.add(json.dumps(x))
    return out[-KEEP_HISTORY:]


def merge_state(theirs, ours):
    theirs = theirs if isinstance(theirs, dict) else {}
    ours = ours if isinstance(ours, dict) else {}
    out = {}
    for mode in list(dict.fromkeys([*theirs, *ours])):
        out[mode] = {}
        for key in ("done", "tried"):
            vals = set((theirs.get(mode) or {}).get(key, [])) | set((ours.get(mode) or {}).get(key, []))
            out[mode][key] = sorted(vals, key=lambda v: _when(v).replace(tzinfo=None))[-KEEP_STATE:]
    return out


def main():
    msg = sys.argv[1] if len(sys.argv) > 1 else "Save used topics and schedule"
    ours_history, ours_state = read(HISTORY, []), read(STATE, {})
    extra = collect_extra()
    if extra:
        print(f"keeping {len(extra)} web story file(s)")
    for attempt in range(1, 7):
        f = git("fetch", "-q", "origin", "main")
        if f.returncode == 0:
            git("reset", "-q", "--hard", "origin/main")      # untracked output/ files are kept
            (ROOT / HISTORY).write_text(json.dumps(merge_history(read(HISTORY, []), ours_history), indent=1))
            (ROOT / STATE).write_text(json.dumps(merge_state(read(STATE, {}), ours_state), indent=1) + "\n")
            git("add", HISTORY, STATE)
            restore_extra(extra)
            if git("diff", "--cached", "--quiet").returncode == 0:
                print("nothing new to save")
                return
            git("commit", "-q", "-m", msg)
            p = git("push", "-q", "origin", "HEAD:main")
            if p.returncode == 0:
                print(f"saved (try {attempt})")
                return
            print(f"push refused (try {attempt}): {p.stderr.strip()[:300]}")
        else:
            print(f"fetch failed (try {attempt}): {f.stderr.strip()[:300]}")
        time.sleep(10 * attempt)
    sys.exit("Could not save history.json / schedule_state.json to main after 6 tries")


if __name__ == "__main__":
    main()
