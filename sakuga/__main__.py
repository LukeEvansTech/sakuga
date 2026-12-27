"""sakuga command line.

python -m sakuga serve                  # web UI on :8080 plus the scheduled sweeps and daily digest
python -m sakuga sweep [--no-notify]    # one sweep now
python -m sakuga digest [--no-notify]   # send the daily digest now
python -m sakuga push-test              # one test alert to every registered phone
python -m sakuga push-forget DEVICE     # remove one phone, by the characters push-test shows
python -m sakuga pictures [--max N] [--dry-run]  # write the 1600px copy of stored photos that lack one
"""

from __future__ import annotations

import argparse
import os
import sys

from fieldkit import logs, push

from . import alerts, config, images, sweep
from .db import DB


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="sakuga")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("push-test")
    sub.add_parser("push-forget").add_argument("device")
    for name in ("sweep", "digest"):
        p = sub.add_parser(name)
        p.add_argument("--no-notify", action="store_true")
    p = sub.add_parser("pictures")
    p.add_argument("--max", type=int)
    p.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    logs.setup()
    s = config.load()
    db = DB(s.common.db_path)

    if a.cmd == "serve":
        import uvicorn  # pylint: disable=import-outside-toplevel

        from .web import create_app  # pylint: disable=import-outside-toplevel

        app = create_app(s, db, start_scheduler=True)
        port = int(os.environ.get("PORT", "8080"))
        uvicorn.run(app, host="0.0.0.0", port=port, log_config=None)  # nosec B104
        return 0
    if a.cmd == "sweep":
        run_id = sweep.run(db, s, trigger="cli", notify_on=not a.no_notify)
        row = db.one("SELECT status FROM runs WHERE id = ?", run_id)
        return 0 if row and row["status"] in ("success", "partial") else 1
    if a.cmd == "digest":
        r = alerts.digest(db, s, notify_on=not a.no_notify)
        print(r)
        return 0 if r in ("sent", "off", "nothing new") else 1
    if a.cmd == "push-test":
        return push_test(db, s)
    if a.cmd == "push-forget":
        said = push.forget_device(db, a.device)
        print(said)
        return 0 if said == "removed" else 1
    if a.cmd == "pictures":
        counts = images.backfill(db, s.img_dir, a.max, a.dry_run)
        print(", ".join(f"{k}: {v}" for k, v in counts.items()))
        return 0
    return 2


def push_test(db: DB, s: config.Settings) -> int:
    """0 when every phone took the alert, or none is registered."""
    with db.tx() as c:
        c.executescript(push.SCHEMA)  # the table the phone's first registration would make
    results = push.test(db, s.common)
    if not results and not db.all("SELECT 1 FROM fk_devices LIMIT 1"):
        print("No devices registered.")
        return 0
    print(push.report(results))
    return 0 if results and all(r.status == 200 for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
