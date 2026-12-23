"""Score the postings the last `python main.py fetch` stored, without starting the web app.

    python score_queued.py            (every user the fetch marked as waiting, or whose run was cut short)
    python score_queued.py --all      (every user who has a search set up, waiting or not)
    python score_queued.py --user 1   (one user, by id)

`fetch` only stores postings and marks each user as waiting; the web app's background worker then matches and scores them
(pipeline.run_user). This runs that same step in the foreground, so you can watch it and close it when it is done. It does not
fetch anything. Stopping it (Ctrl-C) is safe: scores already saved stay, and running it again continues where it stopped."""
from __future__ import annotations

import argparse
import sys

import main
import pipeline
import userdata


def users(conn, only: int | None, everyone: bool) -> list[int]:
    if only is not None:
        return [only]
    if everyone:
        ids = [r["id"] for r in conn.execute("SELECT id FROM users").fetchall()]
        return [i for i in ids if userdata.load_settings(i)["titles"] and userdata.load_profile(i) is not None]
    return [r["user_id"] for r in conn.execute("SELECT user_id FROM user_runs WHERE state IN ('queued', 'matching', 'scoring')").fetchall()]


def run() -> int:
    ap = argparse.ArgumentParser(description="score the stored postings for the users a fetch queued")
    ap.add_argument("--all", action="store_true", help="every user with a search set up, not only the ones waiting")
    ap.add_argument("--user", type=int, help="one user, by id")
    args = ap.parse_args()
    main.load_env()
    conn = pipeline._connect(False)
    try:
        ids = users(conn, args.user, args.all)
    finally:
        conn.close()
    if not ids:
        print("Nobody is waiting. Run `python main.py fetch` first, or use --all.")
        return 0
    for uid in ids:
        print(f"Scoring for user {uid} (this can take a while; Ctrl-C is safe)...", flush=True)
        st = pipeline.run_user(uid)
        print(f"  state: {st.get('state')}  matched: {st.get('matched')}  scored: {st.get('scored')}  waiting: {st.get('waiting')}"
              + (f"\n  message: {st['message']}" if st.get("message") else ""), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(run())
