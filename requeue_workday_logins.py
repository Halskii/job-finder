"""Put the jobs the apply agent flagged as "needs login" on a Workday site back in its queue, so the next `python main.py apply` tries them again.

    python requeue_workday_logins.py          shows which jobs would go back (changes nothing)
    python requeue_workday_logins.py --go     moves them back

A flagged job sits in your Saved list and is skipped by later runs. This sets each one back to unmarked ("new"), which is what puts it back in the
apply queue (apply_state.json keeps its history; a flagged job that is unmarked again is worked on again). A job is only moved when it is still
Saved and still carries the agent's own "needs login" note, so anything you saved, applied to or marked yourself is left alone.
"""
from __future__ import annotations

import argparse
import sys

import apply_agent

NOTE = "Back in the apply queue: the Workday login is retried with the account password in applicant.yaml."


def is_workday(job_id: str, entry: dict) -> bool:
    url = str((entry or {}).get("url") or "").lower()
    return str(job_id).startswith("wd:") or "myworkdayjobs.com" in url or "myworkdaysite.com" in url


def wanted(state: dict) -> list[str]:
    """Ids of the Workday jobs the agent flagged because it could not sign in or create the account."""
    out = []
    for job_id, entry in (state or {}).items():
        entry = entry or {}
        if entry.get("outcome") != "flagged" or not is_workday(job_id, entry):
            continue
        note = str(entry.get("note") or "")
        if note.startswith("Apply agent") and ": needs login." in note:
            out.append(job_id)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--go", action="store_true", help="make the change (without it, only list the jobs)")
    args = ap.parse_args(argv)
    import db
    ids = wanted(apply_agent.load_state())
    conn = db.connect()
    moved, left = [], []
    for job_id in ids:
        row = conn.execute("SELECT company, title, status, notes FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            left.append((job_id, "not in the database"))
        elif row["status"] != "saved" or not str(row["notes"] or "").startswith("Apply agent"):
            left.append((job_id, f"you have changed it since (status {row['status']}), so it is left as it is"))
        else:
            moved.append((job_id, f"{row['title']} at {row['company']}"))
            if args.go:
                db.set_status_exact(conn, job_id, "new", NOTE)
    for job_id, label in moved:
        print(("moved back: " if args.go else "would move back: ") + label)
    for job_id, why in left:
        print(f"left alone: {job_id}: {why}")
    print(f"\n{len(moved)} job(s) {'moved back into' if args.go else 'would go back into'} the queue, {len(left)} left alone.")
    if not args.go and moved:
        print("Run it again with --go to do it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
