"""Is a posting still on its employer's site? Postings a user has stay in the database after the site takes them down (a posting a user has is
never deleted), so a list built from old fetches fills up with jobs that are gone. This asks each posting's own source, the same public
requests the fetch makes, and remembers the answer on the shared posting (`closed_at`, `checked_at`):

  Greenhouse, Lever, Ashby,   the company's whole board comes back in one request; a stored job that is not on it has been taken down
  Recruitee, Personio, Gem
  Workday                     the posting's own detail request: 403 (or 404 / 410) is how it answers for a posting no longer on the board
  Rippling, Workable,         the posting's own detail request: 404 / 410
  BambooHR

Every other source whose postings have a page of their own (Himalayas, Jooble, Jobicy, Remotive, We Work Remotely, SmartRecruiters, each
retailer's own career site) is asked by requesting the posting's own page: 404 / 410 is gone, a page that loads is open. That request follows
the site's robots.txt (a page it disallows is never requested, and a Crawl-delay is waited out), follows a redirect only within the same site,
and for a retailer whose closed postings answer with a redirect (Gap, see retail_sitemap.py) takes the redirect as gone, as its fetch does.
SmartRecruiters answers 200 for a posting that has expired, with "This job has expired" in the page, so for it the page is read for that too.
(Its API, api.smartrecruiters.com, is a different host whose robots.txt turns programs away, so it is never asked; the posting pages are on
jobs.smartrecruiters.com, which has no robots.txt.)

Never asked: the government job sites (their robots.txt asks for crawl delays and visiting hours of their own), Hacker News (a comment never
goes away) and jobs added by hand (they are there for sites that turn programs away). Those postings are never marked: not knowing is not the
same as closed. A request that fails for any other reason (a timeout, a server error, a page behind a login or a bot check) is not an answer
either, so the posting is left as it was and asked about again next time. A site that keeps a closed posting's page up and answering, with
nothing in it that this knows to look for, is read as open: that is the one thing this cannot tell.

A posting a fetch lists again is open again (see db.py and ingest.py), so a mistake here does not last.

Taken-down jobs are left out of the matches (db.top) and are not scored (pipeline.pending): they stay in the Saved list and the tracker, marked."""
from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlsplit

import requests

import reformat
import robotsrules
import sources
from errors import log

OPEN, CLOSED, UNKNOWN = "open", "closed", "unknown"
CHECKABLE = set(reformat.BOARDS) | {"wd", "rp", "wk", "bb", "oh"}   # the id prefixes (see reformat.py) of the sources that can be asked
RECHECK_AFTER = 20 * 3600     # a posting asked about more recently than this is not asked about again
BLOCKED_AFTER = 6             # a Workday site with this many jobs all answering 403 is refusing us, not closed: nothing is marked there
DELAY = 0.4                   # seconds between requests (the same politeness as a fetch)
NOT_ASKED = {"hn", "manual"}   # id prefixes never asked: Hacker News (a comment), jobs added by hand
MAX_HOPS = 3                  # redirects followed when asking a posting's own page
AGENT = "job-finder"          # the name robots.txt rules are read for (the start of sources.UA)
# A page that answers 200 for a posting that is gone, and the words the page then carries: {source: pattern}. Only the sources listed here have
# their page read (up to MAX_PAGE bytes); for the others the answer's headers are all that is looked at.
EXPIRED = {"smartrecruiters": re.compile(r'jobad--empty-state[^>]*>\s*<h2[^>]*>\s*This job has expired', re.I)}
MAX_PAGE = 400_000            # bytes of a page read when looking for those words (an expired SmartRecruiters page is about 100 KB)
_robots: dict = {}            # {site: parsed robots.txt, True when it has none, None when it could not be read}; cleared at the start of each sweep
FRESH_FOR = 3600              # a board read this recently by a fetch is not asked again: what it listed then is the answer
_fresh: dict = {}             # {(id prefix, board): (when it was read, the ids it listed)}, filled by a fetch (remember_board)
OWN_SERVER = {"rc", "pn", "bb"}   # id prefixes of the platforms where every company's board is on a server of its own


def remember_board(prefix: str, slug: str, ids) -> None:
    """A fetch just read this whole board without trouble: keep what it listed, so the check that follows the fetch does not ask again."""
    _fresh[(prefix, slug)] = (time.monotonic(), frozenset(ids))


def forget_boards() -> None:
    _fresh.clear()


def _fresh_board(prefix: str, slug: str):
    """The ids a fetch found on this board a moment ago, or None when it was not read lately (or not read without trouble)."""
    hit = _fresh.get((prefix, slug))
    return hit[1] if hit and time.monotonic() - hit[0] < FRESH_FOR else None


def prefix_of(job_id: str) -> str:
    return job_id.split(":", 1)[0]


def _source_of(row) -> str:
    try:
        return row["source"] or ""
    except (KeyError, IndexError):
        return ""


def _is_government(source: str) -> bool:
    import gov_sources
    return source in gov_sources.GOV_SOURCES


def can_check(job_id: str, source: str = "") -> bool:
    """True when this job's source can be asked whether it still has the posting: by its API, or (for the sources that have a page for each
    posting) by asking for that page. `source` is the posting's source name (its id prefix alone does not say whether it is a government site)."""
    prefix = prefix_of(job_id)
    if prefix in CHECKABLE:
        return True
    return prefix not in NOT_ASKED and not _is_government(source)


def _rules(origin: str):
    """The robots.txt of one site, asked for once per sweep. No file (any 4xx) means nothing is off limits; one that cannot be read (a
    server error, no answer) is None, and nothing is requested from that site."""
    if origin in _robots:
        return _robots[origin]
    rules = None
    try:
        r = sources._session().get(origin + "/robots.txt", timeout=sources.TIMEOUT)
    except requests.RequestException as ex:
        log.warning("Could not read %s/robots.txt: %s", origin, ex)
    else:
        if r.status_code == 200:
            rules = robotsrules.Robots()
            rules.parse(r.text.splitlines())
        elif r.status_code < 500:
            rules = True
    _robots[origin] = rules
    return rules


def _allowed(url: str) -> bool:
    parts = urlsplit(url)
    rules = _rules(f"{parts.scheme}://{parts.netloc}")
    if rules is None:
        return False
    return True if rules is True else rules.can_fetch(AGENT, url)


def _crawl_pause(url: str) -> None:
    """Wait out a Crawl-delay the site's robots.txt asks for, beyond the pause the sweep already makes between requests."""
    parts = urlsplit(url)
    rules = _robots.get(f"{parts.scheme}://{parts.netloc}")
    wait = rules.crawl_delay(AGENT) if isinstance(rules, robotsrules.Robots) else None
    if wait and wait > DELAY:
        time.sleep(wait - DELAY)


def _follows_redirects(source: str) -> bool:
    """False for a retailer whose closed postings answer with a redirect to a page its robots.txt blocks (see retail_sitemap.py)."""
    import retail_sitemap
    site = retail_sitemap.SITES.get(source)
    return True if site is None else bool(site.follow)


def _read(response, limit: int) -> str:
    """The start of an answer's page, at most `limit` bytes."""
    chunks, size = [], 0
    for chunk in response.iter_content(chunk_size=65536):
        chunks.append(chunk)
        size += len(chunk)
        if size >= limit:
            break
    return b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")


def check_page(row) -> str:
    """The state of one job from its own page: 404 / 410 is gone, a page that loads is open, anything else (or a page robots.txt keeps
    programs from) is unknown. Nothing is downloaded beyond the answer's headers."""
    url = row["url"] or ""
    if not url.lower().startswith(("http://", "https://")):
        return UNKNOWN
    follow = _follows_redirects(_source_of(row))
    for _ in range(MAX_HOPS + 1):
        if not _allowed(url):
            return UNKNOWN
        marker = EXPIRED.get(_source_of(row))
        try:
            r = sources._session().get(url, timeout=sources.TIMEOUT, allow_redirects=False, stream=True)
            body = _read(r, MAX_PAGE) if marker and 200 <= r.status_code < 300 else ""
            r.close()
        except requests.RequestException as ex:
            log.warning("Could not check %s: %s", row["id"], ex)
            return UNKNOWN
        _crawl_pause(url)
        code = r.status_code
        if code in (404, 410):
            return CLOSED
        if 200 <= code < 300:
            return CLOSED if marker and marker.search(body) else OPEN
        if 300 <= code < 400:
            if not follow:
                return CLOSED
            nxt = urljoin(url, r.headers.get("Location", ""))
            if urlsplit(nxt).netloc.lower() != urlsplit(url).netloc.lower():
                return UNKNOWN
            url = nxt
            continue
        return UNKNOWN
    return UNKNOWN


def check_board(prefix: str, slug: str, ids: list[str]) -> dict[str, str]:
    """{job id: state} for stored jobs of one company's board, from one request for the whole board."""
    module, name = reformat.BOARDS[prefix]
    have = _fresh_board(prefix, slug)
    if have is not None:
        return {i: OPEN if i in have else CLOSED for i in ids}
    try:
        have = {j.id for j in getattr(module, name)(slug)}
    except Exception as ex:
        if reformat._is_gone(ex, prefix):          # the whole board is gone
            return {i: CLOSED for i in ids}
        log.warning("Could not check the %s board %s: %s", prefix, slug, ex)
        return {i: UNKNOWN for i in ids}
    return {i: OPEN if i in have else CLOSED for i in ids}


def check_one(row) -> str:
    """The state of one job from its own detail request."""
    prefix = prefix_of(row["id"])
    if prefix == "wd" and not reformat.WORKDAY_URL.match(row["url"] or ""):
        return UNKNOWN                              # its address does not say where to ask
    try:
        reformat.SINGLES[prefix](row)
    except Exception as ex:
        if reformat._is_gone(ex, prefix):
            return CLOSED
        log.warning("Could not check %s: %s", row["id"], ex)
        return UNKNOWN
    return OPEN


def _tasks(rows) -> dict:
    """Group the jobs by what has to be asked: a board once however many of its jobs there are, any other job on its own. In the order of
    the first (best) job of each."""
    tasks: dict[tuple, list] = {}
    for r in rows:
        prefix = prefix_of(r["id"])
        if prefix in reformat.BOARDS:
            tasks.setdefault(("board", prefix, r["id"].split(":", 2)[1]), []).append(r)
        elif prefix in CHECKABLE:
            tasks[("one", r["id"])] = [r]
        elif can_check(r["id"], _source_of(r)):
            tasks[("page", r["id"])] = [r]
    return tasks


def _unblock(results: dict[str, str]) -> None:
    """A Workday site that answered 403 for every one of several jobs is refusing requests rather than having closed them all: forget those."""
    sites: dict[str, list[str]] = {}
    for job_id in results:
        if prefix_of(job_id) == "wd":
            sites.setdefault(job_id.split(":", 2)[1], []).append(job_id)
    for ids in sites.values():
        if len(ids) >= BLOCKED_AFTER and all(results[i] == CLOSED for i in ids):
            for i in ids:
                results[i] = UNKNOWN


def record(conn, results: dict[str, str], now: float | None = None) -> None:
    """Remember the answers on the shared postings. An unknown answer changes nothing."""
    now = time.time() if now is None else now
    for job_id, state in results.items():
        if state == CLOSED:
            conn.execute("UPDATE postings SET closed_at = COALESCE(closed_at, ?), checked_at = ? WHERE id = ?", (now, now, job_id))
        elif state == OPEN:
            conn.execute("UPDATE postings SET closed_at = NULL, checked_at = ? WHERE id = ?", (now, job_id))
    conn.commit()


def _server(key: tuple, group: list) -> str:
    """A name for the server a task asks, so that one server is only ever asked one thing at a time."""
    if key[0] == "board":
        return f"{key[1]}:{key[2]}" if key[1] in OWN_SERVER else key[1]
    row = group[0]
    prefix = prefix_of(row["id"])
    if key[0] == "one" and prefix != "wd":
        return f"{prefix}:{row['id'].split(':', 2)[1]}" if prefix in OWN_SERVER else prefix
    return urlsplit(row["url"] or "").netloc.lower() or prefix


def sweep(conn, rows, delay: float = DELAY, progress=None, stop=None, workers: int = 32) -> dict:
    """Ask about these jobs (rows with id and url) and remember the answers. One server is asked one thing at a time with a pause between
    requests, and up to `workers` different servers are asked at once. A board a fetch read a moment ago is not asked at all (see
    remember_board). `progress(done, total)` is called after each task and `stop` (a threading.Event) ends the run early. Returns
    {"open", "closed", "unknown"} counts (a job whose source cannot be asked is not counted)."""
    tasks = _tasks(rows)
    _robots.clear()
    results: dict[str, str] = {}
    lanes: dict[str, list] = {}
    for key, group in tasks.items():
        lanes.setdefault(_server(key, group), []).append((key, group))
    guard = threading.Lock()
    done = [0]

    def ask(key, group) -> dict:
        if key[0] == "board":
            return check_board(key[1], key[2], [r["id"] for r in group])
        return {group[0]["id"]: check_page(group[0]) if key[0] == "page" else check_one(group[0])}

    def run_lane(items) -> None:
        for key, group in items:
            if stop is not None and stop.is_set():
                return
            asked = not (key[0] == "board" and _fresh_board(key[1], key[2]) is not None)
            answer = ask(key, group)
            with guard:
                results.update(answer)
                done[0] += 1
                if progress:
                    progress(done[0], len(tasks))
            if asked:
                time.sleep(delay)

    if len(lanes) <= 1 or workers <= 1:
        for items in lanes.values():
            run_lane(items)
    else:
        with ThreadPoolExecutor(max_workers=min(int(workers), len(lanes)), thread_name_prefix="check") as pool:
            for fut in [pool.submit(run_lane, items) for items in lanes.values()]:
                fut.result()
    _unblock(results)
    record(conn, results)
    counts = {OPEN: 0, CLOSED: 0, UNKNOWN: 0}
    for state in results.values():
        counts[state] += 1
    return counts


def due_rows(conn, min_score: int, max_age: float = RECHECK_AFTER, now: float | None = None) -> list:
    """The jobs this person is looking at (the matches, and everything they saved) that can be asked about and have not been
    asked about lately, best first."""
    cutoff = (time.time() if now is None else now) - max_age
    rows = conn.execute("SELECT id, source, url, title, company FROM jobs WHERE status IN ('new', 'saved') AND (status = 'saved' OR score >= ?)"
                        " AND (checked_at IS NULL OR checked_at < ?) ORDER BY score DESC NULLS LAST", (min_score, cutoff)).fetchall()
    return [r for r in rows if can_check(r["id"], _source_of(r))]


def check_job(conn, job_id: str, now: float | None = None) -> dict:
    """Ask about one job now (unless it was asked about lately). {"state", "checked", "supported"}; LookupError for a job the person does
    not have. The state is "closed" or "open" as last found, or "unknown" for a source that cannot be asked or a failed request."""
    row = conn.execute("SELECT id, source, url, title, company, closed_at, checked_at FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise LookupError(job_id)
    if not can_check(job_id, _source_of(row)):
        return {"state": UNKNOWN, "checked": None, "supported": False}
    now = time.time() if now is None else now
    if not (row["checked_at"] and now - row["checked_at"] < RECHECK_AFTER):
        sweep(conn, [row], delay=0)
        row = conn.execute("SELECT closed_at, checked_at FROM jobs WHERE id = ?", (job_id,)).fetchone()
    state = CLOSED if row["closed_at"] else OPEN if row["checked_at"] else UNKNOWN
    return {"state": state, "checked": row["checked_at"], "supported": True}


def summary(conn, min_score: int, now: float | None = None) -> dict:
    """What the page says about it: how many of this person's jobs are known to be taken down, and how many could be asked about and
    have not been lately."""
    closed = conn.execute("SELECT COUNT(*) AS n FROM jobs WHERE closed_at IS NOT NULL AND status IN ('new', 'saved')").fetchone()["n"]
    last = conn.execute("SELECT MAX(checked_at) AS t FROM jobs WHERE status IN ('new', 'saved')").fetchone()["t"]
    return {"closed": closed, "due": len(due_rows(conn, min_score, now=now)), "last": last}


def sweep_everyone(min_score: int, delay: float = DELAY, workers: int = 32, stop=None, progress=None) -> dict:
    """After a fetch: ask about the jobs of every user (a posting shared by several is asked about once). Returns the total counts. A
    problem with one user's jobs is logged and does not stop the rest."""
    import pipeline
    import userdata
    anon = pipeline._connect(False)
    try:
        ids = [r["id"] for r in anon.execute("SELECT id FROM users").fetchall()]
    finally:
        anon.close()
    total = {OPEN: 0, CLOSED: 0, UNKNOWN: 0}
    for uid in ids:
        conn = pipeline._connect(uid)
        try:
            if stop is not None and stop.is_set():
                break
            own = userdata.report_min_score(uid, min_score)      # each search profile has its own smallest score
            for state, n in sweep(conn, due_rows(conn, own), delay=delay, workers=workers, stop=stop, progress=progress).items():
                total[state] += n
        except Exception:
            log.exception("Could not check which of user %s's postings are still open", uid)
        finally:
            conn.close()
    return total
