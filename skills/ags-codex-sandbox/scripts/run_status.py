"""Read local controller records. This is not a live remote sandbox probe."""

import argparse
import datetime
import json
import os
import sqlite3
import time
from pathlib import Path


def snapshot(run):
    out = {
        "time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "run_dir": str(run),
        "live_remote_probe": False,
    }
    p = run / "sandbox_ids.json"
    if p.exists():
        out["sandbox_ids"] = json.loads(p.read_text())
    p = run / "queue.sqlite3"
    if p.exists():
        with sqlite3.connect(p.as_uri() + "?mode=ro", uri=True) as db:
            out["counts"] = dict(
                db.execute("SELECT status,COUNT(*) FROM tasks GROUP BY status")
            )
    for name in ["controller.json", "progress.json"]:
        p = run / name
        if not p.exists():
            continue
        data = json.loads(p.read_text())
        allowed = (
            "pid",
            "controller_pid",
            "status",
            "started_at",
            "ended_at",
            "time",
            "counts",
            "inspection_interval_seconds",
            "output",
        )
        out[name] = {k: data[k] for k in allowed if k in data}
        out[name]["record_age_seconds"] = round(time.time() - p.stat().st_mtime, 1)
        pid = data.get("pid", data.get("controller_pid"))
        if pid:
            try:
                os.kill(pid, 0)
                alive = True
            except ProcessLookupError:
                alive = False
            except PermissionError:
                alive = "unknown_permission"
            out[name]["pid_exists"] = alive
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--run-dir", required=True)
    p.add_argument("--watch", type=int, default=0)
    a = p.parse_args()
    if a.watch < 0:
        raise SystemExit("--watch must be nonnegative")
    run = Path(a.run_dir).resolve()
    while True:
        print(json.dumps(snapshot(run), ensure_ascii=False, indent=2), flush=True)
        if not a.watch:
            break
        time.sleep(a.watch)


if __name__ == "__main__":
    main()
