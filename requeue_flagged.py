"""Put the jobs the apply agent flagged, except the ones stuck on a password or sign-in, back in its queue.

    python requeue_flagged.py          shows which jobs would go back (changes nothing)
    python requeue_flagged.py --go     moves them back

Use it after teaching the agent new answers (applicant.yaml) so the jobs it could not finish are tried again. A flagged job sits in your Saved
list and is skipped by later runs; this sets each one back to unmarked ("new"), which puts it back in the apply queue (apply_state.json keeps its
history). Jobs flagged for a password, sign-in, account or login problem stay where they are, since a new answer does not fix those. A job is only
moved when it is still Saved and still carries the agent's own note, so anything you saved, applied to or marked yourself is left alone.
"""
from __future__ import annotations

import argparse
import re
import sys

import apply_agent

NOTE = "Back in the apply queue: the agent has new answers and may tick required agreements (applicant.yaml)."
LOGIN_ISSUE = re.compile(r"password|sign[- ]?in\b|log[- ]?in\b|create account|verification code|one-time code|needs login", re.I)


def wanted(state: dict, review: dict) -> list[str]:
    """Ids of the flagged jobs whose problem is not a password or sign-in: their state note and everything the morning review says about them."""
    said = {e.get("id"): e for e in (review or {}).get("jobs", [])}
    out = []
    for job_id, entry in (state or {}).items():
        entry = entry or {}
        if entry.get("outcome") != "flagged":
            continue
        note = str(entry.get("note") or "")
        if not note.startswith("Apply agent"):
            continue
        r = said.get(job_id) or {}
        text = " ".join([note, str(r.get("reason") or ""), str(r.get("state_text") or "")] + [str(q) for q in r.get("questions") or []])
        if not LOGIN_ISSUE.search(text):
            out.append(job_id)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--go", action="store_true", help="make the change (without it, only list the jobs)")
    args = ap.parse_args(argv)
    import db
    ids = wanted(apply_agent.load_state(), apply_agent.load_state(apply_agent.REVIEW_FILE))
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
