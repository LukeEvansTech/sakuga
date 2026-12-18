"""Read-only check of the live app: the last sweeps, the newest sweep's searches, cels and email.

Run it in the pod, which has Python and the database but not this file:

    kubectl -n custom exec -i deploy/sakuga -- python - < deploy/live.py

It opens /data/sakuga.db read-only and prints tab-separated lines. Search names are printed as
they are stored, so a name with an apostrophe ("kiki's delivery service cel") counts like any other.
"""

import sqlite3

DB = "file:/data/sakuga.db?mode=ro"


def main() -> None:
    con = sqlite3.connect(DB, uri=True)
    con.row_factory = sqlite3.Row

    print("# runs: id, status, started, finished, listings, kept, new cels, model calls, cost")
    rows = con.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 3").fetchall()
    for r in rows:
        print(
            *(r[k] for k in ("id", "status", "started", "finished", "listings", "kept")),
            r["new_cels"],
            r["llm_calls"],
            f"${r['llm_cost'] or 0:.2f}",
            r["error"] or "",
            sep="\t",
        )
    if not rows:
        return
    rid = rows[0]["id"]

    searches = con.execute(
        "SELECT name, count, error, partial FROM run_sources WHERE run_id = ?", (rid,)
    ).fetchall()
    by_site: dict[str, int] = {}
    for s in searches:
        site = s["name"].split(":", 1)[0]
        by_site[site] = by_site.get(site, 0) + 1
    print(f"# run {rid}: {len(searches)} searches", *sorted(by_site.items()), sep="\t")
    bad = [s for s in searches if s["error"] or s["partial"] or s["count"] is None]
    print(f"# run {rid}: {len(bad)} searches failed or partial")
    for s in bad:
        print(s["name"], s["count"], s["error"] or "", "partial" if s["partial"] else "", sep="\t")

    print(f"# cels first seen in run {rid}: id, show, kind, baseline, emailed")
    started = rows[0]["started"]
    finished = rows[0]["finished"] or "9999"
    for c in con.execute(
        "SELECT id, franchise, kind, baseline, mailed FROM cels"
        " WHERE first_seen BETWEEN ? AND ? ORDER BY id",
        (started, finished),
    ):
        print(*c, sep="\t")

    print("# last emails: id, created, cels, result")
    for d in con.execute("SELECT id, created, cels, result FROM digests ORDER BY id DESC LIMIT 2"):
        print(*d, sep="\t")
    last = con.execute("SELECT value FROM kv WHERE key = 'mail_last_result'").fetchone()
    print("mail_last_result", last[0] if last else "", sep="\t")


if __name__ == "__main__":
    main()
