"""Bring the applications in a Simplify export (Simplify_Tracked_Jobs_....csv) into the tracker, without adding a job twice.

    python import_simplify.py simplify_tracked_jobs.csv            look only: prints what would happen, changes nothing
    python import_simplify.py simplify_tracked_jobs.csv --write    do it
    ... --saved                                                    also bring the SAVED rows (never applied to) into your Saved list

For each application in the file (rows marked APPLIED or REJECTED):
- Already in the tracker (same company and title): skipped. If Simplify says it was rejected and the tracker still says applied, the
  tracker is set to rejected.
- In your jobs but not applied to (in the match queue, Saved or the Trash): that job is marked applied, with Simplify's date, so the
  apply agent never applies to it again.
- Not in your jobs at all: added as a new tracker entry (source "simplify"), with Simplify's link and date. The export has no posting
  text, so the entry has none.

"Same" means the same company and title after tidying both: capitals, punctuation, "The", "Inc", "LLC" and the like are ignored, and
"Software Engineer II" equals "Software Engineer 2". Rows in the file that are the same by that rule count once (the earliest date)."""
from __future__ import annotations

import argparse
import csv
import hashlib
import re
import sys
import time
from datetime import date
from pathlib import Path

SOURCE = "simplify"
ROMAN = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5"}
COMPANY_NOISE = {"the", "inc", "incorporated", "llc", "ltd", "corp", "corporation", "co", "company", "companies", "technologies", "hr", "us", "usa", "group", "holdings"}
STATUS = {"APPLIED": "applied", "REJECTED": "rejected", "SAVED": "saved"}
RANK = {"rejected": 2, "applied": 1, "saved": 0}


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower().replace("'", "").replace("’", ""))


def company_key(name: str) -> str:
    kept = [w for w in words(name) if w not in COMPANY_NOISE]
    return "".join(kept or words(name))


def title_key(title: str) -> str:
    return "".join(ROMAN.get(w, "senior" if w == "sr" else w) for w in words(title))


def same_company(a: str, b: str) -> bool:
    """Equal, or one name inside the other ("Grainger" and "W.W. Grainger"), for names long enough that this is not chance."""
    if not a or not b:
        return False
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    return len(short) >= 5 and short in long


def read_rows(path: Path, with_saved: bool) -> tuple[list[dict], int]:
    """The file's applications, one per company and title: ({"company", "title", "location", "url", "status", "applied", "note"}, rows read)."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        raw = [r for r in csv.DictReader(f) if (r.get("Job Title") or "").strip() and (r.get("Company Name") or "").strip()]
    merged: list[dict] = []
    for r in raw:
        status = STATUS.get((r.get("Status") or "").strip().upper())
        if not status or (status == "saved" and not with_saved):
            continue
        applied = (r.get("Applied Date") or "").strip()
        applied = applied if re.fullmatch(r"\d{4}-\d{2}-\d{2}", applied) else ""
        if status != "saved" and not applied:
            applied = (r.get("Status Date") or "").strip()
        row = {"company": r["Company Name"].strip()[:200], "title": r["Job Title"].strip()[:200], "location": (r.get("Location") or "").strip()[:200],
               "url": (r.get("Job URL") or "").strip()[:2000], "status": status, "applied": applied,
               "status_date": (r.get("Status Date") or "").strip(), "ck": company_key(r["Company Name"]), "tk": title_key(r["Job Title"])}
        twin = next((m for m in merged if m["tk"] == row["tk"] and same_company(m["ck"], row["ck"])), None)
        if not twin:
            merged.append(row)
            continue
        if RANK[row["status"]] > RANK[twin["status"]]:          # rejected beats applied beats saved
            twin["status"], twin["status_date"] = row["status"], row["status_date"]
        if row["applied"] and (not twin["applied"] or row["applied"] < twin["applied"]):
            twin["applied"] = row["applied"]
        twin["copies"] = twin.get("copies", 1) + 1
    return merged, len(raw)


def note_for(row: dict) -> str:
    text = f"Imported from Simplify {date.today().isoformat()}."
    if row["status"] == "rejected":
        text += f" Rejected {row['status_date']}."
    return text


def plan(rows: list[dict], have: list[dict]) -> list[dict]:
    """What to do with each row. `have` is every job this person has: {"id", "company", "title", "location", "status", "applied_at"}."""
    by_title: dict[str, list[dict]] = {}
    for job in have:
        by_title.setdefault(title_key(job["title"]), []).append(job)
    steps = []
    for row in rows:
        found = [j for j in by_title.get(row["tk"], []) if same_company(company_key(j["company"]), row["ck"])]
        tracked = [j for j in found if j.get("applied_at")]
        if row["status"] == "saved":
            steps.append({"do": "skip", "row": row, "job": found[0]} if found else {"do": "add", "row": row})
        elif tracked:
            job = tracked[0]
            if row["status"] == "rejected" and job["status"] == "applied":
                steps.append({"do": "reject", "row": row, "job": job})
            else:
                steps.append({"do": "skip", "row": row, "job": job})
        elif found:
            places = set(words(row["location"])) - {"usa", "us", "remote", "in", "united", "states"}
            best = max(found, key=lambda j: len(places & set(words(j.get("location") or ""))))
            steps.append({"do": "mark", "row": row, "job": best, "others": len(found) - 1})
            best["applied_at"] = row["applied"]          # so a later row for the same job counts as a duplicate
        else:
            steps.append({"do": "add", "row": row})
    return steps


def carry_out(conn, steps: list[dict]) -> None:
    now = time.time()
    for step in steps:
        row, note = step["row"], note_for(step["row"])
        if step["do"] == "reject":
            conn.execute("UPDATE user_jobs SET status = 'rejected', notes = CASE WHEN COALESCE(notes, '') = '' THEN ? ELSE notes || ' ' || ? END WHERE job_id = ?",
                         (note, note, step["job"]["id"]))
        elif step["do"] == "mark":
            conn.execute("UPDATE user_jobs SET status = ?, applied_at = ?, notes = CASE WHEN COALESCE(notes, '') = '' THEN ? ELSE notes || ' ' || ? END WHERE job_id = ?",
                         (row["status"], row["applied"], note, note, step["job"]["id"]))
        elif step["do"] == "add":
            basis = row["url"].split("#")[0].rstrip("/").lower() or f"{row['ck']}|{row['tk']}"
            jid = f"{SOURCE}:{hashlib.sha1(basis.encode('utf-8')).hexdigest()[:16]}"
            text = "Imported from Simplify. The export does not include the posting's text; use the link to see it."
            import db
            conn.execute(
                "INSERT INTO postings (id, source, company, title, location, url, posted, description, dedupe_key, formatted, pay_unit, fetched_at, last_seen)"
                " VALUES (?,?,?,?,?,?,?,?,?,1,'year',?,?) ON CONFLICT (id) DO NOTHING",
                (jid, SOURCE, row["company"], row["title"], row["location"], row["url"], row["applied"] or date.today().isoformat(), text,
                 db.dedupe_key(row["company"], row["title"]), now, now))
            conn.execute("INSERT INTO user_jobs (user_id, job_id, quick_score, status, first_seen, notes, applied_at) VALUES (?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                         (conn.user_id, jid, 0, row["status"], now, note, row["applied"] or None))
    conn.commit()


def report(steps: list[dict], read: int, kept: int, wrote: bool) -> str:
    will = "" if wrote else "would be "
    groups = {"add": f"{will}added to the tracker", "mark": f"already in your jobs, {will}marked applied", "reject": f"in the tracker as applied, {will}set to rejected",
              "skip": "already there, left alone"}
    lines = [f"{read} rows in the file, {kept} separate applications after joining repeats."]
    for do, label in groups.items():
        chosen = [s for s in steps if s["do"] == do]
        lines.append(f"\n{len(chosen)} {label}:")
        for s in chosen:
            r = s["row"]
            line = f"  {r['applied'] or 'no date':10}  {r['status']:8}  {r['company']} | {r['title']}"
            if s.get("job") and do != "add":
                line += f"   <- {s['job']['company']} | {s['job']['title']} ({s['job']['status']})"
            if s.get("others"):
                line += f"   [{s['others']} more with this title stay where they are]"
            lines.append(line)
    if not wrote:
        lines.append("\nNothing was changed. Run it again with --write to do this.")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="Bring a Simplify export into the tracker without duplicates.")
    ap.add_argument("file")
    ap.add_argument("--write", action="store_true", help="make the changes (without it, only a preview is printed)")
    ap.add_argument("--saved", action="store_true", help="also add the SAVED rows to your Saved list")
    args = ap.parse_args()
    path = Path(args.file)
    if not path.exists():
        sys.exit(f"{path} not found.")
    rows, read = read_rows(path, args.saved)
    import db
    import main as app
    app.load_env()
    conn = db.connect()
    have = [dict(r) for r in conn.execute("SELECT id, company, title, location, status, applied_at FROM jobs").fetchall()]
    steps = plan(rows, have)
    if args.write:
        carry_out(conn, steps)
    print(report(steps, read, len(rows), args.write))


if __name__ == "__main__":
    main()
