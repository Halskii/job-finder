"""The shared fetch: read every job source once for everyone, keep the postings, drop the ones nobody lists any more, and queue each
user for a new search of the result.

    python main.py fetch        (run it daily, from a scheduler; the web app can also do it itself, see `fetch_every_hours`)

Postings are stored for all users with the text the source's list gives. Sites that list only titles (Workday, SmartRecruiters, ...)
store how to read the full posting, and it is read the first time someone's search selects the posting (ensure_details), so
nobody pays for thousands of requests nobody needs."""
from __future__ import annotations

import json
import logging
import threading
import time

import psycopg

import boards
import db
import filters
import sources
import userdata

log = logging.getLogger("job-finder")
LOCK = 7305422          # held while a fetch runs, so two servers (or a server and a command) never fetch at the same time
CRAWL_LOCK = 7305423     # held while a crawl runs
RETRY_AFTER = 3600       # seconds to wait before trying a crawl or a fetch again after it was started (it may have failed)
MAX_DETAIL_TRIES = 3    # a posting whose full text cannot be read this many times is left alone (it is probably gone)

STORE_SQL = ("INSERT INTO postings (id, source, company, title, location, url, posted, pay_min, pay_max, pay_unit, description, dedupe_key,"
             " formatted, detail, fetched_at, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?)"
             " ON CONFLICT (id) DO UPDATE SET last_seen = excluded.last_seen, closed_at = NULL,"      # listed again: it is open
             " description = CASE WHEN COALESCE(postings.description, '') = '' THEN excluded.description ELSE postings.description END,"
             " pay_min = CASE WHEN COALESCE(postings.description, '') = '' THEN excluded.pay_min ELSE postings.pay_min END,"
             " pay_max = CASE WHEN COALESCE(postings.description, '') = '' THEN excluded.pay_max ELSE postings.pay_max END,"
             " pay_unit = CASE WHEN COALESCE(postings.description, '') = '' THEN excluded.pay_unit ELSE postings.pay_unit END")


TOUCH_SQL = "UPDATE postings SET last_seen = ?, closed_at = NULL WHERE id = ANY(?)"      # listed again, text already stored: one small statement for many


def known_ids(conn) -> frozenset:
    """The ids of every posting stored with its text. The board readers skip rebuilding the text of these (see sources.use_known), and they
    are marked as still listed with one small statement instead of being sent to the database again in full."""
    ids = frozenset(r["id"] for r in conn.execute("SELECT id FROM postings WHERE COALESCE(description, '') <> ''").fetchall())
    conn.commit()
    return ids


def search_titles(cfg: dict, conn) -> list[str]:
    """The titles to search for: the ones in config.yaml plus everyone's own, without repeats. Sites that search by title use these."""
    out, seen = [], set()
    titles = list(cfg.get("titles", []))
    for r in conn.execute("SELECT id FROM users").fetchall():
        titles += userdata.load_settings(r["id"])["titles"]
    for t in titles:
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def _save(conn, jobs, max_age_days: int, known=None) -> int:
    """Write these postings (see store). Rows are built and written 1000 at a time, never all at once. A posting that arrives without its
    text because the text is already stored (`known`, see known_ids) is only marked as still listed. Returns how many were too old to keep."""
    now, rows, seen, old = time.time(), [], [], 0

    def flush():
        if rows:
            conn.executemany(STORE_SQL, rows)
            rows.clear()
        if seen:
            conn.execute(TOUCH_SQL, (now, list(seen)))
            seen.clear()
        conn.commit()
    for j in jobs:
        if j.posted and not filters.age_ok(j.posted, max_age_days):
            old += 1
            continue
        if known is not None and not j.description and j.id in known:
            seen.append(j.id)
            if len(seen) >= 5000:
                flush()
            continue
        if j.description:
            sources.fill_pay(j)   # an hourly rate in the text, when no yearly pay is listed
        rows.append((j.id, j.source, j.company, j.title, j.location, j.url, j.posted, j.pay_min, j.pay_max, j.pay_unit or "year",
                     j.description or "", db.dedupe_key(j.company, j.title), json.dumps(j.detail) if j.detail else None, now, now))
        if len(rows) >= 1000:
            flush()
    flush()
    return old


class Saver:
    """Stores postings as the readers hand them over, one source at a time, so a fetch of every source never holds every posting in
    memory at once (the text of a full fetch is hundreds of megabytes). Calling it with a list stores that list; `stats()` gives the
    totals. Readers run several at once, so only one call writes at a time."""

    def __init__(self, conn, max_age_days: int = 90, known=None):
        self.conn, self.max_age, self.lock, self.known = conn, max_age_days, threading.Lock(), known
        self.fetched = self.old = 0
        self.before = conn.execute("SELECT COUNT(*) AS n FROM postings").fetchone()["n"]
        conn.commit()      # the count must not leave a transaction open through the minutes of reading that follow

    def __call__(self, jobs) -> None:
        with self.lock:
            self.fetched += len(jobs)
            self.old += _save(self.conn, jobs, self.max_age, self.known)

    def stats(self) -> dict:
        after = self.conn.execute("SELECT COUNT(*) AS n FROM postings").fetchone()["n"]
        self.conn.commit()
        return {"fetched": self.fetched, "new": after - self.before, "skipped_old": self.old}


def store(conn, jobs: list, max_age_days: int = 90) -> dict:
    """Keep these postings for everyone. A posting already stored is only marked as still listed (and given its text if it had none).
    Postings clearly older than `max_age_days` are not kept. Returns {"fetched", "new", "skipped_old"}."""
    saver = Saver(conn, max_age_days)
    saver(jobs)
    return saver.stats()


def give_back_memory() -> None:
    """After a big fetch, hand the freed memory back to the system (Python and the C library keep it otherwise, so the process stays
    large long after the postings are gone). Linux only; anywhere else this does nothing."""
    import gc
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


def _delete(conn, ids: list) -> int:
    try:
        n = conn.execute("DELETE FROM postings WHERE id = ANY(?)", (ids,)).rowcount
        conn.commit()
        return n
    except psycopg.errors.ForeignKeyViolation:   # some of these are somebody's job: leave those, delete the rest one by one
        if len(ids) == 1:
            return 0
        return sum(_delete(conn, [i]) for i in ids)


def purge(conn, days: int) -> int:
    """Delete postings no source has listed for `days` days, except any that a user has among their jobs (the database refuses to
    delete those, and they are skipped). Returns how many were deleted."""
    stale = [r["id"] for r in conn.execute("SELECT id FROM postings WHERE last_seen < ?", (time.time() - days * 86400,)).fetchall()]
    return sum(_delete(conn, stale[i:i + 200]) for i in range(0, len(stale), 200))


def ensure_details(conn, ids: list, workers: int = 16, delay: float = 0.4) -> int:
    """Read the full text of these postings from their sources, for those that were stored with only a title, and keep it for everyone.
    One server is never asked for two things at once. Returns how many could not be read this time."""
    import main
    rows = conn.execute("SELECT id, source, company, title, location, url, posted, detail FROM postings WHERE id = ANY(?)"
                        " AND COALESCE(description, '') = '' AND detail IS NOT NULL AND detail_tries < ?", (list(ids), MAX_DETAIL_TRIES)).fetchall()
    jobs = [sources.Job(r["id"], r["source"], r["company"], r["title"], r["location"] or "", r["url"] or "", r["posted"], "", detail=json.loads(r["detail"]))
            for r in rows]
    if not jobs:
        return 0
    failed = main.prefetch_details(jobs, workers, delay)
    for j in jobs:
        if j.id in failed or not j.description:
            conn.execute("UPDATE postings SET detail_tries = detail_tries + 1 WHERE id = ?", (j.id,))
            continue
        sources.fill_pay(j)
        # A site whose list shows only a rough title (Home Depot) gives the real title here, and one with several brands (Gap Inc.) the brand.
        conn.execute("UPDATE postings SET title = ?, company = ?, dedupe_key = ?, description = ?, location = ?, posted = ?, pay_min = ?, pay_max = ?,"
                     " pay_unit = ?, formatted = 1 WHERE id = ?",
                     (j.title, j.company, db.dedupe_key(j.company, j.title), j.description, j.location, j.posted, j.pay_min, j.pay_max,
                      j.pay_unit or "year", j.id))
    conn.commit()
    return sum(1 for j in jobs if j.id in failed or not j.description)


def check_open(cfg: dict) -> int:
    """Ask each source whether the postings people are looking at are still there (see liveness.py), so the matches they are queued for are
    not full of jobs that have been taken down. `check_open: false` in config.yaml turns it off. Returns how many were found taken down; a
    failure is logged and never fails the fetch."""
    if str(cfg.get("check_open", True)).strip().lower() in ("false", "0", "no", "off"):
        return 0
    import liveness
    import main
    minutes = float(cfg.get("check_open_minutes", 4))
    stop, started, last = threading.Event(), time.time(), [time.time()]
    timer = threading.Timer(max(1.0, minutes * 60), stop.set)          # the check never holds a fetch up for longer than this
    timer.daemon = True
    timer.start()

    def progress(done: int, total: int) -> None:
        if time.time() - last[0] >= 20 or done == total:
            last[0] = time.time()
            main.log(f"  Checking which postings are still open: {done:,} of {total:,} sites and postings asked ({main._clock(time.time() - started)}).")
    try:
        main.log(f"Checking which postings are still on the employers' sites (at most {minutes:g} minutes; the rest wait for the next fetch)...")
        counts = liveness.sweep_everyone(int((cfg.get("scoring") or {}).get("report_min_score", 60)), delay=float(cfg.get("request_delay", 0.4)),
                                         workers=int(cfg.get("check_workers", 32)), stop=stop, progress=progress)
    except Exception:
        log.exception("Could not check which postings are still open")
        return 0
    finally:
        timer.cancel()
    main.log(f"Checked which postings are still on the employers' sites: {counts['closed']:,} taken down, {counts['open']:,} still open, "
             f"{counts['unknown']:,} could not be told."
             + (f" Stopped at the {minutes:g} minute limit; the ones not reached are left as they were and asked about next time." if stop.is_set() else ""))
    return counts["closed"]


def queue_all_users(conn) -> int:
    """Mark every user who has a search set up as waiting for a new run. The web app's worker picks them up. Returns how many."""
    import pipeline
    n = 0
    for r in conn.execute("SELECT id FROM users").fetchall():
        if userdata.load_settings(r["id"])["titles"] and userdata.load_profile(r["id"]) is not None:
            pipeline.mark_queued(r["id"])
            n += 1
    return n


def due(conn, hours: float, now: float | None = None) -> bool:
    """True when the last shared fetch was more than `hours` ago (or there never was one)."""
    last = float(db.get_meta(conn, "fetch_all_last") or 0)
    return hours > 0 and (time.time() if now is None else now) - last >= hours * 3600


def run_fetch(cfg: dict | None = None, connect=None, queue_users: bool = True) -> dict:
    """Fetch every source, keep the postings, drop stale ones, and queue the users. Returns what happened. Only one fetch runs at a
    time: if another is already going, this returns {"skipped": ...} straight away."""
    import discovery
    import main
    import pipeline
    conn = (connect or pipeline._connect)(False)
    try:
        cfg = cfg if cfg is not None else discovery.load_config(main.ROOT, conn)
        if not conn.execute("SELECT pg_try_advisory_lock(?) AS ok", (LOCK,)).fetchone()["ok"]:
            return {"skipped": "another fetch is already running"}
        try:
            cfg = {**cfg, "titles": search_titles(cfg, conn)}
            started = time.time()
            db.set_meta(conn, "fetch_attempt", str(started))
            outcomes: list = []
            import liveness
            liveness.forget_boards()
            known = known_ids(conn)          # postings already stored with their text: not rebuilt, not sent again
            saver = Saver(conn, int(cfg.get("store_max_age_days", 90)), known)
            saver(main.collect(cfg, conn, outcomes, sink=saver, known=known))     # the big readers store as they go; what comes back is the small rest
            read_done = time.time()
            stats = saver.stats()
            boards.record(conn, outcomes)
            stats["boards_removed"] = len(boards.prune(conn))   # found gone fetch after fetch: no longer worth asking
            stats["purged"] = purge(conn, int(cfg.get("keep_postings_days", 14)))
            kept_done = time.time()
            stats["closed"] = check_open(cfg)          # boards read a moment ago are not asked again (liveness.remember_board)
            liveness.forget_boards()
            db.set_meta(conn, "fetch_all_last", str(time.time()))
            stats["queued"] = queue_all_users(conn) if queue_users else 0
            stats["seconds"] = round(time.time() - started)
            main.log(f"  Time: reading and storing {main._clock(read_done - started)}, clearing out old postings {main._clock(kept_done - read_done)}, "
                     f"checking which are still open {main._clock(time.time() - kept_done)}.")
            main.log(f"\nJob Retrieval Complete: {stats['new']:,} new postings stored ({stats['fetched']:,} read), "
                     f"{stats['queued']} user(s) queued, {stats['seconds'] // 60}m {stats['seconds'] % 60:02d}s.")
            return stats
        finally:
            conn.execute("SELECT pg_advisory_unlock(?)", (LOCK,))
            conn.commit()
            give_back_memory()
    finally:
        conn.close()


# ---------------------------------------------------------------- finding boards, and what the web app does on its own

def _base(titles) -> set:
    return set(filters.base_title_strings(titles))


def crawled_titles(conn, cfg: dict) -> set:
    """The titles (without levels, lowercase) boards have already been searched for. The first time this is asked on a database that
    already has a crawl behind it (the crawl cache file is there), it starts from the titles in config.yaml, which that crawl used."""
    raw = db.get_meta(conn, "crawl_titles")
    if raw is None:
        import crawl
        import main
        cache = main.ROOT / crawl.CACHE_FILE
        seeded = _base(cfg.get("titles", [])) if cache.exists() else set()
        db.set_meta(conn, "crawl_titles", json.dumps(sorted(seeded)))
        db.set_meta(conn, "crawl_last", str(cache.stat().st_mtime if cache.exists() else 0))
        return seeded
    return set(json.loads(raw))


def uncrawled_titles(conn, cfg: dict) -> list[str]:
    """Titles someone searches for that no crawl has looked for boards with yet."""
    done = crawled_titles(conn, cfg)
    return [t for t in search_titles(cfg, conn) if _base([t]) - done]


def crawl_due(conn, days: float, now: float | None = None) -> bool:
    return days > 0 and (time.time() if now is None else now) - float(db.get_meta(conn, "crawl_last") or 0) >= days * 86400


def run_crawl(conn, cfg: dict, root, only_new: bool = False, systems=None, crawls: int = 4, keep_all: bool = False,
              recheck: bool = False, add: bool = True, log=print) -> dict:
    """Find boards for everyone's titles (see crawl.run). With only_new, just for the titles nobody has crawled for, asking again about
    boards rejected before, since the titles are different now. One crawl at a time. Remembers which titles have been crawled."""
    import crawl
    if not conn.execute("SELECT pg_try_advisory_lock(?) AS ok", (CRAWL_LOCK,)).fetchone()["ok"]:
        return {"skipped": "another crawl is already running"}
    try:
        everything = search_titles(cfg, conn)
        titles = uncrawled_titles(conn, cfg) if only_new else everything
        if only_new and not titles:
            return {"new": 0, "problems": [], "unavailable": False, "titles": []}
        db.set_meta(conn, "crawl_attempt", str(time.time()))
        res = crawl.run(conn, cfg, root, titles, systems, crawls, keep_all, only_new or recheck, add, log)
        res["titles"] = titles
        if add and not res["unavailable"] and not res["problems"] and not systems:   # a complete crawl: remember what it covered
            db.set_meta(conn, "crawl_titles", json.dumps(sorted(crawled_titles(conn, cfg) | _base(titles))))
            if not only_new:
                db.set_meta(conn, "crawl_last", str(time.time()))
        return res
    finally:
        conn.execute("SELECT pg_advisory_unlock(?)", (CRAWL_LOCK,))
        conn.commit()


def next_job(conn, cfg: dict, crawl_every_days: float, fetch_every_hours: float, now: float | None = None,
             retry_hours: float | None = None) -> str | None:
    """What the web app should do next on its own: 'crawl_new' (someone has titles no crawl covered), 'crawl' (the monthly one), 'fetch'
    (the daily one), or None. A crawl or fetch that was started less than `retry_hours` ago (default 1) is not started again, in case it
    failed. A crawl that cannot finish cleanly never marks its titles as covered, so this is also how often 'crawl_new' (and the fetch
    that follows it) can repeat: set it to 24 to have the web app do at most one such round a day."""
    now = time.time() if now is None else now
    wait = RETRY_AFTER if not retry_hours else retry_hours * 3600
    recent = lambda key: now - float(db.get_meta(conn, key) or 0) < wait
    if not recent("crawl_attempt"):
        if uncrawled_titles(conn, cfg):
            return "crawl_new"
        if crawl_due(conn, crawl_every_days, now):
            return "crawl"
    if fetch_every_hours and due(conn, fetch_every_hours, now) and not recent("fetch_attempt"):
        return "fetch"
    return None


def run_job(job: str, connect=None) -> dict:
    """Do one thing next_job asked for. A crawl that finds new boards is followed by a fetch, so their postings are there at once."""
    import discovery
    import main
    import pipeline
    conn = (connect or pipeline._connect)(False)
    try:
        cfg = discovery.load_config(main.ROOT, conn)
        if job == "fetch":
            return {"fetch": run_fetch(cfg, connect)}
        out = {"crawl": run_crawl(conn, cfg, main.ROOT, only_new=(job == "crawl_new"), log=lambda *a: None)}
        if out["crawl"].get("new"):
            out["fetch"] = run_fetch(None, connect)
        return out
    finally:
        conn.close()
