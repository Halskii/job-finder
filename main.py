"""job-finder: collect postings, filter them, score fit with Claude, and keep a tracker.

Usage:
  python main.py run [--no-llm] [--limit N] [--fetch-only-new]
  python main.py list [--top N] [--min-score S]
  python main.py mark <id-fragment> <applied|saved|skipped|interview|rejected|offer> [note]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse


import db
import boards
import discovery
import hosted_sites
import feed_sources
import filters
import gov_sources
import retail_sources
import scorer
import sources

ROOT = Path(__file__).parent
STATUSES = {"new", "saved", "applied", "skipped", "interview", "offer", "accepted", "rejected", "withdrawn"}


def load_env() -> None:
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def read_resume_file(home: Path | None = None) -> str:
    """Prefer resume.pdf, then resume.txt / resume.md, in the user's folder (the project folder by default). Returns raw text, or '' if none exists."""
    home = home or ROOT
    pdf = home / "resume.pdf"
    if pdf.exists():
        from pypdf import PdfReader
        text = "\n".join((p.extract_text() or "") for p in PdfReader(str(pdf)).pages)
        return text.replace("ﬁ", "fi").replace("ﬂ", "fl")   # PDF ligatures
    for name in ("resume.txt", "resume.md"):
        path = home / name
        if path.exists():
            return path.read_text(encoding="utf-8")
    return ""


# A phone number such as (555) 123-4567, 555-123-4567, or 555.123.4567. Ordinary numbers like 100,000 or 2018 do not match.
PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[-. ]?)?\(?\d{3}\)?[-. ]?\d{3}[-. ]\d{4}(?!\d)")


def load_resume(home: Path | None = None) -> str:
    """Load the resume. Contact lines (email, phone, links) are removed before anything is sent to the API."""
    raw = read_resume_file(home)
    if not raw:
        return ""
    keep = []
    for line in raw.splitlines():
        low = line.lower()
        if "@" in low or "linkedin.com" in low or "github.com" in low or PHONE_RE.search(line):
            continue
        keep.append(line)
    return "\n".join(keep).strip()


def log(msg: str) -> None:
    print(msg, flush=True)


PLATFORMS = [kind for kind, _, _ in discovery.BOARD_FETCHERS] + ["workday", *hosted_sites.SYSTEMS]   # the names `platforms:` in config.yaml accepts


def platform_enabled(cfg: dict, name: str) -> bool:
    """False when the `platforms:` section of config.yaml turns this board platform off. One that is not listed is on.
    SmartRecruiters is off whatever the file says while its API host's robots.txt keeps programs out (sources.SMARTRECRUITERS_ALLOWED)."""
    if name == "smartrecruiters" and not sources.SMARTRECRUITERS_ALLOWED:
        return False
    return bool((cfg.get("platforms") or {}).get(name, True))


def _hand_on(got: list, sink) -> tuple[list, int]:
    """(what to keep, how many there were). With a `sink`, the postings go to it at once and nothing is kept; a sink that fails is not
    a source that failed, so it is called outside the readers' error handling."""
    n = len(got)
    if sink:
        sink(got)
        return [], n
    return got, n


OWN_SERVER = {"personio", "bamboohr"}   # platforms where every company's board is on a server of its own (Recruitee's count requests together)
_spent: dict[str, list] = {}           # family -> [(seconds, source)], filled while a fetch runs, for the "slowest sources" lines


def _note(family: str, name: str, t0: float) -> None:
    _spent.setdefault(family, []).append((time.time() - t0, str(name)))


def _clock(seconds: float) -> str:
    return f"{int(seconds) // 60}m {int(seconds) % 60:02d}s"


def collect(cfg: dict, conn=None, outcomes: list | None = None, sink=None, known=None, timings: dict | None = None) -> list[sources.Job]:
    """Read every source. The five families (company boards, Workday, feeds, government, retailers) are different servers, so they are
    all read at the same time; the whole fetch takes about as long as the slowest of them, not the sum.

    When `outcomes` is a list, each board's result is added to it as (system, board, 'ok' | 'gone' | 'error'). With a `sink` (a function
    taking a list of postings), the company boards, Workday and the retailers hand each source's postings to it as soon as they are read
    instead of keeping them, so memory stays small; what is returned is then only the rest (feeds, government). `known` is the set of
    posting ids already stored with their text: the board readers skip rebuilding that text (see sources.use_known). `timings`, when
    given, is filled with how long each family took, in seconds."""
    delay = cfg.get("request_delay", 0.4)
    src = cfg.get("sources", {})
    for name in cfg.get("platforms") or {}:   # a typo would otherwise switch nothing off and say nothing
        if name not in PLATFORMS:
            log(f"  platforms: '{name}' is not a platform name (ignored). Names: {', '.join(PLATFORMS)}")
    for kind in PLATFORMS:
        if not platform_enabled(cfg, kind) and src.get(kind):
            log(f"  {kind:10s} turned off (config.yaml `platforms`, or its site does not allow programs), {len(src[kind])} board(s) not read")
    workday = (src.get("workday", []) or []) if platform_enabled(cfg, "workday") else []
    sources.reset_gates(cfg.get("host_workers"))
    _spent.clear()
    feed_plan = plan_feeds(cfg, conn)          # the only part that needs the database, so it is done here, before the threads start
    board_outcomes: list = []
    workday_outcomes: list = []
    families = [("boards", lambda: collect_boards(cfg, board_outcomes, sink, known)),
                ("workday", lambda: collect_workday(cfg, workday, delay, workday_outcomes, sink)),
                ("feeds", lambda: read_feeds(feed_plan, cfg)),
                ("government", lambda: collect_government(cfg)),
                ("retail", lambda: collect_retail(cfg, sink))]
    hosted_outcomes: list = []
    hosted = {name: src[name] for name in hosted_sites.SYSTEMS if src.get(name) and platform_enabled(cfg, name)}
    if hosted:
        families.append(("hosted", lambda: collect_hosted(cfg, hosted, delay, hosted_outcomes, sink)))
    took: dict[str, float] = {}

    def timed(name, fn):
        t0 = time.time()
        try:
            return fn()
        finally:
            took[name] = time.time() - t0

    with ThreadPoolExecutor(max_workers=len(families), thread_name_prefix="family") as pool:
        futures = [pool.submit(timed, name, fn) for name, fn in families]
    jobs: list[sources.Job] = []
    for fut in futures:          # in the order above, whatever order they finished in; a family that failed outright raises here
        jobs += fut.result()
    if outcomes is not None:
        outcomes += board_outcomes + workday_outcomes + hosted_outcomes
    if timings is not None:
        timings.update(took)
    log("  Time per family (read side by side): " + ", ".join(f"{name} {_clock(took.get(name, 0))}" for name, _ in families))
    for name, _ in families:
        worst = sorted(_spent.get(name, []), reverse=True)[:6]
        if worst and worst[0][0] >= 20:
            log(f"  Slowest in {name} ({len(_spent[name])} sources): " + ", ".join(f"{label} {_clock(sec)}" for sec, label in worst))
    slowed = {host: n for host, n in sources.pushbacks.items() if n}
    if slowed:
        log("  Asked to slow down by: " + ", ".join(f"{host} ({n}x)" for host, n in sorted(slowed.items())) + ". Waited and asked again.")
    if sources.refused:
        log("  STILL REFUSING after every retry: " + ", ".join(sorted(sources.refused)) + ". Their sources were skipped this time (they stay on your list and "
            "their stored postings are kept). The server is probably blocking this address for a while: try again later.")
    return jobs


def collect_boards(cfg: dict, outcomes: list | None = None, sink=None, known=None) -> list[sources.Job]:
    """Every company board (Greenhouse, Lever, Ashby, ...). Each platform has readers of its own (`fetch_workers` of them, 8 unless
    config.yaml says otherwise; twice that where every board is on its own server), so a platform with hundreds of boards never holds
    up the others. No pause between boards: sources.py keeps one server to a few requests at once and waits when it says to slow down.
    A board read without trouble is remembered for the open-posting check that follows a fetch, so it is not asked a second time."""
    import liveness
    import reformat
    src = cfg.get("sources", {})
    per_platform = max(1, int(cfg.get("fetch_workers", 8)))
    prefixes = {name: prefix for prefix, (_, name) in reformat.BOARDS.items()}      # reader's name -> the start of its job ids
    plan = [(kind, fn_name, getattr(mod, fn_name)) for kind, mod, fn_name in discovery.BOARD_FETCHERS if platform_enabled(cfg, kind)]

    def one(task):
        kind, fn_name, fn, slug = task
        try:
            got, err = fn(slug), None
        except Exception as e:  # bad slug, rate limit, network: skip and keep going
            got, err = [], e
        if err is None and fn_name in prefixes:
            liveness.remember_board(prefixes[fn_name], str(slug), [j.id for j in got])
        return (kind, slug, *_hand_on(got, sink), err)

    pools, futures = [], []
    try:
        for kind, fn_name, fn in plan:
            slugs = src.get(kind, []) or []
            if not slugs:
                continue
            workers = min(len(slugs), per_platform * 2 if kind in OWN_SERVER else per_platform)
            pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=kind, initializer=sources.use_known, initargs=(known,))
            pools.append(pool)
            futures += [pool.submit(one, (kind, fn_name, fn, slug)) for slug in slugs]
        results = {}
        for fut in as_completed(futures):          # lines print as boards finish
            kind, slug, got, n, err = results[id(fut)] = fut.result()
            if err:
                log(f"  {kind:10s} {slug:18s} skipped ({type(err).__name__}: {str(err)[:70]})")
            else:
                log(f"  {kind:10s} {slug:18s} {n:4d} postings")
    finally:
        for pool in pools:
            pool.shutdown(wait=True, cancel_futures=True)
    jobs: list[sources.Job] = []
    for f in futures:          # jobs keep config order
        kind, slug, got, n, err = results[id(f)]
        jobs += got
        if outcomes is not None:
            outcomes.append((kind, slug, boards.status_of(err)))
    return jobs


def collect_retail(cfg: dict, sink=None) -> list[sources.Job]:
    """Retailer career sites (Lowe's, ...), on by default; set `enabled: false` under `retailers:` in config.yaml to turn one off.
    Each is searched with the same title words as Workday plus `retail_titles` (store and warehouse jobs), since a retailer lists
    thousands of store jobs next to a few corporate roles and the search has to name the kind of job wanted."""
    conf_all = cfg.get("retailers") or {}
    delay = cfg.get("request_delay", 0.4)
    terms = filters.workday_terms(cfg)
    terms += [t for t in filters.base_title_strings(cfg.get("retail_titles", [])) if t not in terms]
    plan = [p for p in retail_sources.RETAIL_SOURCES if (conf_all.get(p[0]) or {}).get("enabled", True)]

    def one(item):
        conf = conf_all.get(item[0]) or {}
        t0 = time.time()
        try:
            got, err = getattr(retail_sources, item[2])(conf.get("search_terms") or terms, conf.get("pages", 8), delay), None
        except Exception as e:   # a site that is down or renamed must not stop the others
            got, err = [], e
        _note("retail", item[0], t0)
        return (item, *_hand_on(got, sink), err)

    jobs: list[sources.Job] = []
    with ThreadPoolExecutor(max_workers=max(1, len(plan))) as pool:   # different servers, so read at once; each is read one request at a time
        futures = [pool.submit(one, p) for p in plan]
        done = {}
        for fut in as_completed(futures):
            (key, label, _), got, n, err = done[id(fut)] = fut.result()
            name = f"{key:12s} {'(' + label + ')':14s}"
            log(f"  {name} skipped ({type(err).__name__}: {str(err)[:70]})" if err else f"  {name} {n:4d} postings")
        for f in futures:   # keep the order of the list, whatever order the sites finished in
            jobs += done[id(f)][1]
    return jobs


def collect_workday(cfg: dict, entries: list[dict], delay: float, outcomes: list | None = None, sink=None) -> list[sources.Job]:
    """Read every Workday site. Sites are different servers, so many are read at once (`workday_workers`, default 128);
    each site is still read one request at a time, with `request_delay` between requests."""
    terms, pages = filters.workday_terms(cfg), cfg.get("workday_max_pages", 3)
    gov_terms = terms + [t for t in filters.base_title_strings(cfg.get("gov_titles", [])) if t not in terms]
    retail_terms = terms + [t for t in filters.base_title_strings(cfg.get("retail_titles", [])) if t not in terms]

    def one(entry):
        t0 = time.time()
        try:   # an entry marked `gov: true` (a city, university, or agency) is also searched with the government titles, and `retail: true` with the retail ones
            got, err = sources.fetch_workday(entry, gov_terms if entry.get("gov") else retail_terms if entry.get("retail") else terms, pages, delay), None
        except Exception as e:   # a site that is down or renamed must not stop the others
            got, err = [], e
        _note("workday", entry.get("name", entry["tenant"]), t0)
        return (entry, *_hand_on(got, sink), err)

    jobs: list[sources.Job] = []
    with ThreadPoolExecutor(max_workers=max(1, min(len(entries) or 1, int(cfg.get("workday_workers", 128)))), thread_name_prefix="workday") as pool:
        futures = [pool.submit(one, e) for e in entries]
        done = {}
        for fut in as_completed(futures):
            entry, got, n, err = done[id(fut)] = fut.result()
            name = entry.get("name", entry["tenant"])
            if err:
                log(f"  workday    {name:18s} skipped ({type(err).__name__}: {str(err)[:70]})")
            else:
                log(f"  workday    {name:18s} {n:4d} postings")
        for f in futures:   # keep the order of the list, whatever order the sites finished in
            entry, got, n, err = done[id(f)]
            jobs += got
            if outcomes is not None:
                outcomes.append(("workday", entry, boards.status_of(err)))
    return jobs


def collect_hosted(cfg: dict, boards_by_system: dict, delay: float, outcomes: list | None = None, sink=None) -> list[sources.Job]:
    """Read the employers stored as Oracle Recruiting Cloud and iCIMS boards (hosted_sites.py), with the same search words as Workday.
    Each is on a server of its own, so `hosted_workers` (32) are read at once, one request at a time each."""
    terms = filters.workday_terms(cfg)
    plan = [(system, entry) for system, entries in boards_by_system.items() for entry in entries]

    def one(item):
        system, entry = item
        t0 = time.time()
        try:
            got, err = hosted_sites.FETCHERS[system](entry, terms, delay), None
        except Exception as e:   # a site that is down or renamed must not stop the others
            got, err = [], e
        _note("hosted", entry.get("name") or entry["host"], t0)
        return (item, *_hand_on(got, sink), err)

    jobs: list[sources.Job] = []
    with ThreadPoolExecutor(max_workers=max(1, min(len(plan) or 1, int(cfg.get("hosted_workers", 32)))), thread_name_prefix="hosted") as pool:
        for (system, entry), got, n, err in pool.map(one, plan):
            name = entry.get("name") or entry["host"]
            log(f"  {system:10s} {name:18s} skipped ({type(err).__name__}: {str(err)[:70]})" if err else f"  {system:10s} {name:18s} {n:4d} postings")
            jobs += got
            if outcomes is not None:
                outcomes.append((system, entry, boards.status_of(err)))
    return jobs


def prefetch_details(jobs: list[sources.Job], workers: int, delay: float) -> set[str]:
    """Fetch the full posting for each job. Jobs are grouped by server: different servers are asked at the same time
    (up to `workers`), but one server only ever gets one request at a time. Returns the ids that failed."""
    by_host: dict[str, list[sources.Job]] = {}
    for j in jobs:
        by_host.setdefault(urlparse(j.detail.get("api") or j.url).netloc, []).append(j)

    lock = threading.Lock()
    state = {"done": 0, "next": 10}

    def advance() -> None:
        with lock:
            state["done"] += 1
            pct = 100 * state["done"] // len(jobs)
            if pct >= state["next"] or state["done"] == len(jobs):
                while state["next"] <= pct:
                    state["next"] += 10
                log(f"  [{min(pct, 100):3d}%] full postings read: {state['done']} of {len(jobs)}")

    def fetch_group(group):
        bad = []
        for j in group:
            try:
                sources.fill_detail(j)
            except Exception:
                bad.append(j.id)
            advance()
            time.sleep(delay)
        return bad

    failed: set[str] = set()
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        for bad in pool.map(fetch_group, by_host.values()):
            failed.update(bad)
    return failed


GOV_LANES = {"maryland": "jobaps", "connecticut": "jobaps", "delaware": "jobaps",   # three states on one server (jobapscloud.com)
             "utah": "csod", "kentucky": "csod"}                                      # two on one server that asks for a 10 second crawl delay


def collect_government(cfg: dict) -> list[sources.Job]:
    """Federal (USAJobs, needs a free key in .env), Texas HHS and the state job sites. On by default; set `enabled: false` under
    `government:` in config.yaml to turn one off. Each site is a server of its own, so they are read at the same time; a site is still
    read one request at a time with its own pauses, and sites that share a server (GOV_LANES) take turns as before."""
    gov = cfg.get("government") or {}
    delay = cfg.get("request_delay", 0.4)
    tasks: list[tuple[str, object]] = []          # (lane, function returning this source's jobs), in the order they are listed

    def reader(name: str, label: str, fetch, check_empty: bool = True):
        def run() -> list[sources.Job]:
            t0 = time.time()
            try:
                got = fetch()
                _note("government", name, t0)
                log(f"  {name:12s} {label:14s} {len(got):4d} postings")
                if not got and check_empty:
                    log(f"             {name}: no postings found; the site's page layout may have changed")
                return got
            except Exception as e:
                log(f"  {name:12s} {label:14s} skipped ({type(e).__name__}: {str(e)[:70]})")
                return []
        return run

    uj = gov.get("usajobs") or {}
    if uj.get("enabled", True):
        load_env()
        key, email = os.environ.get("USAJOBS_API_KEY"), os.environ.get("USAJOBS_EMAIL")
        if not (key and email):
            log(f"  usajobs    skipped (add USAJOBS_API_KEY and USAJOBS_EMAIL to .env; free key at developer.usajobs.gov/apirequest)")
        else:
            tasks.append(("usajobs", reader("usajobs", "(federal)", lambda: gov_sources.fetch_usajobs(
                key, email, uj.get("keywords", ["software developer"]), cfg.get("max_age_days", 30), uj.get("pages", 2), delay), check_empty=False)))
    tx = gov.get("texas_hhs") or {}
    if tx.get("enabled", True):
        tasks.append(("texas_hhs", reader("texas hhs", "(HHSC/DFPS/DSHS)", lambda: gov_sources.fetch_texas_hhs(
            tx.get("search_terms", ["developer", "programmer"]), tx.get("pages", 2), delay))))
    for key_, label, fetch, words in gov_sources.STATE_SOURCES:   # one reader per state job site
        conf = gov.get(key_) or {}
        if not conf.get("enabled", True):
            continue
        tasks.append((GOV_LANES.get(key_, key_), reader(key_, f"({label})", lambda fetch=fetch, conf=conf, words=words: getattr(gov_sources, fetch)(
            conf.get("search_terms", words), conf.get("pages", 2), delay))))
    lanes: dict[str, list[int]] = {}
    for n, (lane, _) in enumerate(tasks):
        lanes.setdefault(lane, []).append(n)
    got: dict[int, list] = {}

    def run_lane(numbers: list[int]) -> None:
        for n in numbers:          # one after another: these share a server
            got[n] = tasks[n][1]()

    if lanes:
        with ThreadPoolExecutor(max_workers=len(lanes), thread_name_prefix="gov") as pool:
            for fut in [pool.submit(run_lane, numbers) for numbers in lanes.values()]:
                fut.result()
    jobs: list[sources.Job] = []
    for n in range(len(tasks)):          # the listed order, whatever order the sites finished in
        jobs += got.get(n, [])
    return jobs


def _feed_terms(feed: dict, cfg: dict) -> list[str]:
    return list(feed.get("terms") or filters.workday_terms(cfg))


# name -> (label for the log, function(feed settings, whole config) -> jobs). Looked up when called, so tests can replace them.
FEEDS = {
    "remotive": lambda f, cfg: sources.fetch_remotive(f.get("categories", ["software-development"])),
    "remoteok": lambda f, cfg: feed_sources.fetch_remoteok(),
    "weworkremotely": lambda f, cfg: feed_sources.fetch_weworkremotely(
        f.get("categories", ["remote-programming-jobs", "remote-devops-sysadmin-jobs", "remote-back-end-programming-jobs"])),
    "jobicy": lambda f, cfg: feed_sources.fetch_jobicy(_feed_terms(f, cfg)),
    "workingnomads": lambda f, cfg: feed_sources.fetch_workingnomads(),
    "himalayas": lambda f, cfg: feed_sources.fetch_himalayas(_feed_terms(f, cfg), f.get("pages", 2)),
    "hackernews": lambda f, cfg: feed_sources.fetch_hn_hiring(f.get("threads", 2)),
    "adzuna": lambda f, cfg: feed_sources.fetch_adzuna(os.environ["ADZUNA_APP_ID"], os.environ["ADZUNA_APP_KEY"], _feed_terms(f, cfg),
                                                       cfg.get("max_age_days", 30), f.get("pages", 2)),
    "jooble": lambda f, cfg: feed_sources.fetch_jooble(os.environ["JOOBLE_API_KEY"], _feed_terms(f, cfg), f.get("pages", 2)),
}
# feeds that need a free key: environment variables and where to get one
FEED_KEYS = {"adzuna": (("ADZUNA_APP_ID", "ADZUNA_APP_KEY"), "free keys at developer.adzuna.com"),
             "jooble": (("JOOBLE_API_KEY",), "a free key on request at jooble.org/api/about")}


def plan_feeds(cfg: dict, conn) -> list[tuple[str, dict]]:
    """The feeds to read this time: [(name, its settings)]. Each is on only when `enabled: true` under `feeds:`. Remotive asks for at
    most about four requests a day; the others ask not to be polled constantly. So each feed is fetched at most once per its `min_hours`
    (default 6), tracked in the database, and the time is recorded here, before the call, so failures don't cause retries."""
    plan: list[tuple[str, dict]] = []
    if conn is None:
        return plan
    for name in FEEDS:
        feed = (cfg.get("feeds") or {}).get(name) or {}
        if not feed.get("enabled"):
            continue
        if name in FEED_KEYS:
            load_env()
            names, where = FEED_KEYS[name]
            if not all(os.environ.get(n) for n in names):
                log(f"  {name:14s} skipped (add {' and '.join(names)} to .env; {where})")
                continue
        gap = float(feed.get("min_hours", 6)) * 3600
        if time.time() - float(db.get_meta(conn, f"{name}_last_fetch") or 0) < gap:
            log(f"  {name:14s} skipped (fetched recently; it is fetched at most once every {feed.get('min_hours', 6)} hours)")
            continue
        db.set_meta(conn, f"{name}_last_fetch", str(time.time()))
        plan.append((name, feed))
    return plan


def read_feeds(plan: list[tuple[str, dict]], cfg: dict) -> list[sources.Job]:
    """Read the planned feeds, all at once (each is a different site). Job pages link back to the feed's own site, as their terms require."""
    def one(item) -> list[sources.Job]:
        name, feed = item
        try:
            got = FEEDS[name](feed, cfg)
            log(f"  {name:14s} {'(feed)':14s} {len(got):4d} postings")
            return got
        except Exception as e:
            log(f"  {name:14s} {'(feed)':14s} skipped ({type(e).__name__}: {str(e)[:70]})")
            return []

    jobs: list[sources.Job] = []
    if plan:
        with ThreadPoolExecutor(max_workers=len(plan), thread_name_prefix="feed") as pool:
            for got in pool.map(one, plan):          # the order of the list, whatever order they finished in
                jobs += got
    return jobs


def collect_feeds(cfg: dict, conn) -> list[sources.Job]:
    """Aggregator feeds: decide which are due (plan_feeds), then read them (read_feeds)."""
    return read_feeds(plan_feeds(cfg, conn), cfg)


def require_anthropic() -> None:
    """Scoring needs the `anthropic` package. Check before a long fetch, not after it, and say which Python is missing it."""
    try:
        import anthropic  # noqa: F401
    except ImportError:
        venv = ROOT / ".venv" / "Scripts" / "python.exe"
        hint = (f"This project has a virtual environment with it installed. Run:  {venv.relative_to(ROOT)} main.py run"
                if venv.exists() else "Install it with:  pip install -r requirements.txt")
        sys.exit(f"The 'anthropic' package is not installed for the Python running this ({sys.executable}).\n{hint}\n"
                 f"Nothing was fetched. (Fetch only, with no scoring, works without it:  main.py run --no-llm)")


PLAN_FATAL = ("no_cli", "cli_failed", "plan_login", "plan_limit", "plan_model")   # claudecli.FATAL: every further call would fail the same way


def on_plan() -> bool:
    """True when config.yaml says `claude_backend: plan`: Claude calls run through Claude Code on your Claude plan, not an API key."""
    import tailor
    return tailor.backend() == "plan"


def plan_client():
    """The stand-in client for `claude_backend: plan`, or stop with words for the person when Claude Code is not installed."""
    import tailor
    from errors import UserError
    try:
        return tailor.make_client()
    except UserError as ex:
        sys.exit(ex.message)


def cmd_claude_check(args) -> int:
    """Say which way Claude calls go, and with `claude_backend: plan` prove it works: how Claude Code is signed in, then one tiny real
    request with the scoring model. Returns the exit code."""
    import tailor
    from errors import UserError
    if not on_plan():
        log("claude_backend: api. Claude calls use ANTHROPIC_API_KEY (" + ("found" if os.environ.get("ANTHROPIC_API_KEY") else "NOT found") + ") and are billed per token.")
        log("To use your Claude plan instead, set `claude_backend: plan` in config.yaml.")
        return 0
    log("claude_backend: plan. Claude calls run through Claude Code, signed in with your Claude plan.")
    try:
        client = tailor.make_client()
        log(f"Claude Code: {' '.join(client.command)}")
        info = client.status()
        log(f"Signed in: yes ({info.get('authMethod')}" + (f", {info['subscriptionType']} plan" if info.get("subscriptionType") else "") + ")")
        if args.no_call:
            return 0
        model = (tailor.config_value("scoring", {}) or {}).get("model", "claude-haiku-5-5")
        log(f"Asking {model} one short question...")
        msg = client.messages.create(model=model, system="You are a connection test. Answer with exactly the one word asked for and nothing else.",
                                     messages=[{"role": "user", "content": "Reply with the single word: ready"}], **scorer.request_options(model))
        log(f"It answered: {scorer.reply_text(msg).strip()[:80]!r} ({msg.usage.input_tokens:,} tokens in, {msg.usage.output_tokens:,} out)")
        log("Working. Nothing was billed: the request counts against your plan's usage limits.")
        return 0
    except UserError as ex:
        log(ex.message)
        return 1


def run_cap(limit: int | None, scfg: dict) -> int:
    """How many jobs one `run` may score: `--limit`, else `scoring.max_per_run`, else no cap at all when `limits: unlimited: true`."""
    import limits
    return limit or (limits.UNLIMITED if limits.unlimited() else scfg.get("max_per_run", 40))


def cmd_run(args, cfg, profile, conn) -> None:
    """The whole pipeline: fetch every source, filter cheaply, read full postings where a site only lists titles,
    store what is new, then score the best unscored jobs with Claude and write the report."""
    if not args.no_llm:
        load_env()
        if on_plan():
            plan_client()       # is Claude Code installed? Say so before a long fetch, not after it
        elif os.environ.get("ANTHROPIC_API_KEY"):   # without a key, scoring is skipped anyway
            require_anthropic()
    log("Fetching postings...")
    t0 = time.time()
    jobs = collect(cfg, conn)
    t_list = time.time() - t0
    patterns = filters.base_titles(cfg["titles"])
    gov_patterns = patterns + filters.base_titles(cfg.get("gov_titles", []))   # government titles read differently
    retail_patterns = patterns + filters.base_titles(cfg.get("retail_titles", []))   # store and warehouse titles at the retailers
    retail_keys = {key for key, *_ in retail_sources.RETAIL_SOURCES}
    exclude =[w.lower() for w in cfg.get("exclude_title_words", [])]
    loc_excl = filters.compile_exclusions(cfg.get("exclude_locations", []))
    # How many postings each step dropped or kept; printed as the one-line summary after filtering.
    stats = {"fetched": len(jobs), "title": 0, "location": 0, "excluded": 0, "pay": 0, "age": 0, "new": 0, "seen": 0, "dupe": 0, "late": 0}

    log(f"\nFiltering {len(jobs):,} postings...")
    # Pass 1: free filters only, in order of cheapness. A job that fails any of them is never looked up or stored.
    candidates = []
    for job in jobs:
        use_gov = job.source in gov_sources.GOV_SOURCES or job.detail.get("gov")
        use_retail = job.source in retail_keys or job.detail.get("retail")
        if not filters.title_ok(job.title, gov_patterns if use_gov else retail_patterns if use_retail else patterns, exclude):
            continue
        stats["title"] += 1
        if not filters.location_ok(job.location, cfg.get("us_only", True)):
            continue
        stats["location"] += 1
        if not filters.exclusion_ok(job.location, loc_excl):
            stats["excluded"] += 1
            continue
        if conn.execute("SELECT 1 FROM jobs WHERE id=?", (job.id,)).fetchone():
            stats["seen"] += 1
            continue
        if not filters.age_ok(job.posted, cfg.get("max_age_days", 30)):   # a date from the list: no need to fetch the full posting
            stats["age"] += 1
            continue
        candidates.append(job)

    # Sources whose lists have no description need one extra request per job. Only jobs that passed the cheap filters
    # above, and are not already stored from another source, are looked up, several servers at a time.
    need = [j for j in candidates if j.source in sources.DETAIL_FILLERS and not db.is_cross_source_duplicate(conn, j)]
    t1 = time.time()
    if need:
        log(f"Reading the full text of {len(need)} postings that passed the filters (these sites list only titles)...")
    failed = prefetch_details(need, cfg.get("detail_workers", 16), cfg.get("request_delay", 0.4)) if need else set()
    t_detail = time.time() - t1

    # Pass 2: now that descriptions are filled in, apply what could not be checked before (real location, pay,
    # duplicates from other sources) and store the survivors.
    for job in candidates:
        if db.is_cross_source_duplicate(conn, job):   # same company + title already stored from another source
            stats["dupe"] += 1
            continue
        if job.id in failed:   # the lookup failed; it is not stored, so the next run tries it again
            continue
        if job.source in sources.DETAIL_FILLERS and not (filters.location_ok(job.location, cfg.get("us_only", True))
                                                         and filters.exclusion_ok(job.location, loc_excl)):
            stats["late"] += 1   # the full posting revealed the real location(s), and none are allowed
            continue
        if not filters.age_ok(job.posted, cfg.get("max_age_days", 30)):
            stats["age"] += 1
            continue
        sources.fill_pay(job)   # no yearly pay listed? take an hourly rate if the posting gives one
        if not filters.pay_ok(job.pay_max, job.pay_min, cfg.get("min_pay", 0), job.pay_unit):
            stats["pay"] += 1
            continue
        if db.add_job(conn, job, filters.quick_score(job.description, profile)):
            stats["new"] += 1

    log(f"\nFetched {stats['fetched']} | title match {stats['title']} | after location {stats['location']} | "
        f"excluded locations {stats['excluded']} | already seen {stats['seen']} | duplicates {stats['dupe']} | dropped by full location {stats['late']} | too old {stats['age']} | "
        f"below pay {stats['pay']} | NEW {stats['new']}")
    log(f"Time: listing {t_list:.0f}s | full postings {t_detail:.0f}s ({len(need)} looked up)")

    if args.no_llm:
        log("Skipping LLM scoring (--no-llm). Jobs are stored; run again without the flag to score them.")
        return

    load_env()
    plan = on_plan()
    if plan:
        client = plan_client()      # Claude Code signed in with your Claude plan (`claude_backend: plan`); no key is needed or used
    else:
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            log("\nNo ANTHROPIC_API_KEY found (set it in .env or your environment). Skipping scoring.")
            return
        import anthropic
        client = anthropic.Anthropic(api_key=key, max_retries=6)   # retries rate-limit (429) and overloaded responses with backoff
    # Scoring: the stored jobs that look best by keyword overlap are scored first, up to the per-run limit.
    resume_text = load_resume()
    log(f"Resume context: {'loaded' if resume_text else 'none (add resume.txt)'}")
    scfg = cfg.get("scoring", {})
    limit = run_cap(args.limit, scfg)
    db.settle_model(conn)      # with scoring.keep_other_scores: one model, and a job another model scored is not scored again
    # jobs stored before an exclusion was added must not be scored (that would waste API credits)
    todo = visible(db.unscored(conn, limit * 4), loc_excl)[:limit]
    workers = max(1, int(scfg.get("workers", 8)))
    model = db.active_model(conn)      # the model the app is showing (the one in config.yaml until a different one is chosen there)
    log(f"\nScoring {len(todo)} jobs with {model}, {workers} at a time...")
    t2 = time.time()
    tok_in = tok_out = 0

    import experience
    scoring_profile = experience.attach(profile, ROOT)      # with experience.yaml from the project folder, when there is one

    def score_one(row):
        return scorer.score_job(client, model, scoring_profile, row, cfg.get("min_pay", 0), resume_text)

    # The API calls run in worker threads. Results are stored here, one at a time, because a SQLite connection
    # belongs to the thread that made it.
    wait_ok = bool(scfg.get("wait_for_limit_reset", True))
    total, n = len(todo), 0
    while todo:
        finished, limit_said = set(), None      # jobs dealt with in this pass; what Claude Code said if the plan limit was reached
        stopped = False
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(score_one, row): row for row in todo}
            for fut in as_completed(futures):
                row = futures[fut]
                try:
                    res = fut.result()
                    db.save_score(conn, row["id"], res["fit_score"], res["verdict"], res)
                    tok_in += res.get("_in", 0)
                    tok_out += res.get("_out", 0)
                    n += 1
                    finished.add(row["id"])
                    log(f"  [{n}/{total}] {res['fit_score']:3d} {res['verdict']:5s} {row['company']} - {row['title']}")
                except CancelledError:      # not started: a failure that every call would repeat stopped the run (below)
                    continue
                except Exception as e:
                    if plan and getattr(e, "code", None) in PLAN_FATAL:
                        if getattr(e, "code", None) == "plan_limit":
                            limit_said = limit_said or str(getattr(e, "message", e))
                        if not stopped:
                            stopped = True
                            log(f"  Stopped: {e}")
                            for f in futures:
                                f.cancel()
                        continue
                    n += 1
                    finished.add(row["id"])
                    log(f"  [{n}/{total}] error on {row['title']}: {type(e).__name__}: {str(e)[:80]}")
        todo = [row for row in todo if row["id"] not in finished]
        if not (todo and limit_said and wait_ok):
            break
        import claudecli      # the plan limit: wait for the reset, then score the rest (Ctrl-C ends the wait and the run)
        claudecli.wait_for_limit(limit_said, lambda text: log(f"\n{text} {len(todo)} jobs are still to score. Press Ctrl-C to stop instead."),
                                 buffer_minutes=float(scfg.get("limit_buffer_minutes", 3)), retry_minutes=float(scfg.get("limit_retry_minutes", 30)))
        log("The wait is over. Carrying on.")
    log(f"Scoring took {time.time() - t2:.0f}s")
    price = scfg.get("price_per_million_tokens", {})
    cost = tok_in / 1e6 * price.get("input", 0) + tok_out / 1e6 * price.get("output", 0)
    if plan:
        log(f"\nTokens: {tok_in:,} in / {tok_out:,} out | not billed: this ran on your Claude plan and counts against its usage limits "
            f"(the API would have charged about ${cost:.3f} at the prices in config.yaml)")
    else:
        log(f"\nTokens: {tok_in:,} in / {tok_out:,} out | estimated cost ${cost:.3f} "
            f"(uses the prices in config.yaml; check Anthropic's pricing page)")
    write_report(conn, cfg)


def visible(rows, loc_excl) -> list:
    """Drop stored rows whose location is excluded by the current config."""
    return [r for r in rows if filters.exclusion_ok(r["location"], loc_excl)]


def write_report(conn, cfg) -> Path | None:
    """Write reports/<today>.md with the best scored jobs, highest score first. Rerunning on the same day overwrites it."""
    import userdata
    scfg = cfg.get("scoring", {})
    size = scfg.get("report_size", 1000)
    min_score = userdata.report_min_score(getattr(conn, "user_id", None), scfg.get("report_min_score", 60))   # the profile's own cutoff, if it set one
    rows = db.one_per_role(conn, visible(db.top(conn, size * 4, min_score),      # one opening per role, and none for a role already applied to
                                         filters.compile_exclusions(cfg.get("exclude_locations", []))))[:size]
    out_dir = ROOT / "reports"
    out_dir.mkdir(exist_ok=True)
    path = out_dir / f"{date.today().isoformat()}.md"
    lines = [f"# Job matches, {date.today().isoformat()}", ""]
    if not rows:
        lines.append("No scored jobs at or above the report threshold yet.")
    for r in rows:
        a = json.loads(r["analysis"] or "{}")
        lines += [
            f"## {r['score']} | {r['title']} at {r['company']}",
            f"- Location: {r['location'] or 'n/a'} | Pay: {sources.pay_label(r['pay_min'], r['pay_max'], r['pay_unit'])} | Posted: {r['posted'] or 'unknown'}",
            f"- Verdict: **{r['verdict']}** | {a.get('reason', '')}",
            f"- Matched: {', '.join(a.get('matched', [])) or 'n/a'}",
            f"- Missing required: {', '.join(a.get('missing_required', [])) or 'none noted'}",
            f"- Dealbreakers: {', '.join(a.get('dealbreakers', [])) or 'none'}",
            f"- Resume angle: {a.get('resume_angle', '')}",
            f"- Link: {r['url']}",
            f"- ID: `{r['id']}`",
            "",
        ]
    path.write_text("\n".join(lines), encoding="utf-8")
    log(f"\nReport written: {path}")
    return path


def cmd_list(args, cfg, profile, conn) -> None:
    import userdata
    scfg = cfg.get("scoring", {})
    default_min = userdata.report_min_score(getattr(conn, "user_id", None), scfg.get("report_min_score", 60))   # the profile's own cutoff, if it set one
    rows = visible(db.top(conn, args.top * 4, args.min_score if args.min_score is not None else default_min),
                   filters.compile_exclusions(cfg.get("exclude_locations", [])))[:args.top]
    if not rows:
        log("Nothing scored at that threshold yet. Run: python main.py run")
        return
    for r in rows:
        log(f"{r['score']:3d} {r['verdict']:5s} {r['company']:18s} {r['title'][:55]:55s} {r['id']}")


def cmd_discover(args, cfg, profile, conn) -> None:
    """Look for job boards by company name. Shows what it finds; saves only with --add."""
    names = list(args.names)
    if args.file:
        names += [ln.strip() for ln in Path(args.file).read_text(encoding="utf-8").splitlines()
                  if ln.strip() and not ln.lstrip().startswith("#")]
    if not names:
        log("Give company names, e.g.  python main.py discover Stripe Datadog   (or --file companies.txt, one name per line)")
        return
    have = cfg.get("sources", {})
    found: dict[str, list[str]] = {}
    for name in names:
        hits = discovery.probe(name, cfg.get("request_delay", 0.4))
        if not hits:
            log(f"{name}: no board found on {', '.join(k for k, _ in discovery.SYSTEMS)}. If it uses Workday, run: "
                f"python main.py workday-add <careers page URL>")
            continue
        for h in hits:
            m = discovery.matching(h.jobs, cfg)
            known = h.slug.lower() in {str(x).lower() for x in have.get(h.system, []) or []}
            log(f"{name}: {h.system}/{h.slug}: {len(h.jobs)} postings, {len(m)} match your filters"
                f"{' (already in your sources)' if known else ''}")
            sample = (m or h.jobs)[0]
            log(f"    e.g. {sample.title} | {sample.location} | {sample.url}")
            if not known:
                found.setdefault(h.system, []).append(h.slug)
    total = sum(len(v) for v in found.values())
    if not total:
        log("\nNothing new to add.")
    elif args.add:
        boards.add(conn, found, "discover")
        log(f"\nSaved {total} board(s). They are searched on the next run.")
    else:
        log(f"\n{total} new board(s) found, nothing saved. Check the examples above are the right company, "
            f"then run again with --add.")


def cmd_crawl(args, cfg, profile, conn) -> None:
    """Find company boards in bulk from Common Crawl's public web index, check each against the platform's job API, and keep the
    ones that list a posting for anyone's titles (yours and every user's). Saves only with --add. The web app also does this by
    itself every `crawl_every_days` days, and at once when someone saves titles nobody has searched for."""
    import crawl
    import ingest

    systems = [s.strip() for s in args.systems.split(",")] if args.systems else list(crawl.PATTERNS)
    bad = [s for s in systems if s not in crawl.PATTERNS]
    if bad:
        sys.exit(f"Unknown platform(s): {', '.join(bad)}. Choose from: {', '.join(crawl.PATTERNS)}")
    res = ingest.run_crawl(conn, cfg, ROOT, only_new=False, systems=systems, crawls=args.crawls, keep_all=args.keep_all,
                           recheck=args.recheck, add=args.add, log=log)
    if res.get("skipped"):
        log(f"Nothing done: {res['skipped']}.")
        return
    if res["unavailable"]:
        log("Common Crawl's index is not answering right now, so no boards could be looked up. Nothing is wrong with your setup and "
            "nothing was lost. It is a shared free service that sometimes refuses connections for a while after heavy use. "
            "Try again in an hour or so; the command picks up where it stopped.")
        return
    if res["problems"]:
        log(f"\nThe index stopped answering while reading: {', '.join(res['problems'])}. Those were only partly read; "
            f"run the command again later to read the rest.")
    if not args.add:
        log(f"\n{res['new']} new board(s) found, nothing saved. Run again with --add to keep them (checked boards are remembered, so it is quick).")
    else:
        log(f"\nDone: {res['new']} new board(s) saved. They are read by the next `fetch`.")


def read_workday_list(path) -> list[tuple[str, str | None]]:
    """(address, label) for each line of a file: `https://...` or `Company Name | https://...`. Blank lines and # comments are skipped."""
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        label, _, url = line.rpartition("|")
        out.append((url.strip(), label.strip() or None))
    return out


def add_workday_site(conn, url: str, name: str | None, gov: bool = False, retail: bool = False) -> str:
    """Check one Workday careers site and save it. Returns "saved", "known" (already stored) or "failed"."""
    try:
        entry = discovery.parse_workday_url(url, name)
    except ValueError as e:
        log(f"{url}: {e}")
        return "failed"
    if gov:
        entry["gov"] = True   # a state, city or university: also searched with the government titles
    if retail:
        entry["retail"] = True   # a retailer: also searched with the retail titles
    if boards.ident("workday", entry) in {boards.ident("workday", e) for e in boards.load(conn).get("workday", [])}:
        log(f"{entry['name']}: {entry['host']} / {entry['site']} is already saved.")
        return "known"
    try:
        total = discovery.check_workday(entry)
    except Exception as e:
        log(f"Could not read {entry['host']} / {entry['site']} ({type(e).__name__}: {str(e)[:80]}). Nothing saved.")
        return "failed"
    log(f"Workday site {entry['host']} / {entry['site']}: {total} postings.")
    boards.add(conn, {"workday": [entry]}, "workday-add")
    log(f"Saved as '{entry['name']}' (use --name to change the label).")
    return "saved"


def cmd_workday_add(args, cfg, profile, conn) -> None:
    """Add Workday careers sites from page addresses on them: one, several, or a file with one per line."""
    todo = [(args.url, args.name)] if args.url else []
    if getattr(args, "file", None):
        todo += read_workday_list(args.file)
    if not todo:
        log("Give a careers page address, e.g.  python main.py workday-add <URL>   (or --file sites.txt, one `Company | URL` per line)")
        return
    gov, retail = getattr(args, "gov", False), getattr(args, "retail", False)
    results = []
    for i, (url, name) in enumerate(todo):
        if i:
            time.sleep(cfg.get("request_delay", 0.4))   # one site at a time, with the same pause the other fetches use
        results.append(add_workday_site(conn, url, name, gov, retail))
    if len(todo) > 1:
        log(f"\n{results.count('saved')} saved, {results.count('known')} already saved, {results.count('failed')} could not be added.")
        for (url, _), result in zip(todo, results):
            if result == "failed":
                log(f"  not added: {url}")


def cmd_profile(args, cfg, profile, conn) -> None:
    """Rebuild profile.json from resume.pdf, show the differences, and write it only with approval."""
    import shutil
    import profile_gen

    resume_text = load_resume()
    if not resume_text:
        sys.exit("No resume found. Put resume.pdf in the project folder.")
    load_env()
    if on_plan():
        client = plan_client()
    else:
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            sys.exit("No ANTHROPIC_API_KEY found (set it in .env or your environment).")
        import anthropic
        client = anthropic.Anthropic(api_key=key)
    model = cfg.get("profile_model") or cfg.get("scoring", {}).get("model")
    log(f"Reading resume and extracting a profile with {model}...")
    generated = profile_gen.generate(client, model, resume_text)
    new, notes = profile_gen.merge(profile, generated)
    changes = profile_gen.diff(profile, new)
    log("\nChanges compared with the current profile.json:" if changes else "\nNo changes from the resume.")
    for line in changes:
        log(line)
    for n in notes:
        log("\n" + n)
    if not changes:
        return
    if not args.apply:
        if sys.stdin.isatty():
            args.apply = input("\nWrite these changes to profile.json? [y/N] ").strip().lower() == "y"
        if not args.apply:
            log("\nNothing written. Re-run with --apply to accept.")
            return
    shutil.copy(ROOT / "profile.json", ROOT / "profile.json.bak")
    (ROOT / "profile.json").write_text(json.dumps(new, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log("profile.json updated (previous version saved as profile.json.bak).")


def cmd_reformat(args, cfg, profile, conn) -> None:
    """Restore the headings, bullets and bold of postings that were stored as plain text, asking each one's source again."""
    import reformat
    waiting = conn.execute("SELECT COUNT(*) FROM jobs WHERE (formatted IS NULL OR formatted=0)").fetchone()[0]
    log(f"{waiting} postings are stored as plain text; asking their sources again (one request at a time)...")
    counts = reformat.restore_all(conn, delay=cfg.get("request_delay", 0.4),
                                  progress=lambda done, total: log(f"  {done}/{total}") if done % 25 == 0 or done == total else None)
    log(f"Restored {counts['restored']}, no longer online {counts['gone']}, to retry later {counts['failed']}. "
        f"Sources that cannot look up one posting keep their plain text.")


def cmd_fetch(args, cfg, profile, conn) -> None:
    """Read every source once for everyone and keep the postings (see ingest.py). Run it daily from a scheduler. Each user with a search
    set up is then marked as waiting for a new run, which the web app carries out."""
    import ingest
    if args.keep_days:
        cfg = {**cfg, "keep_postings_days": args.keep_days}
    stats = ingest.run_fetch(cfg, queue_users=not args.no_queue)
    if "skipped" in stats:
        log(f"Nothing done: {stats['skipped']}.")
        return
    log(f"\nFetched {stats['fetched']:,} postings: {stats['new']:,} new, {stats['skipped_old']:,} too old to keep. "
        f"Dropped {stats['purged']:,} nobody lists any more. Queued {stats['queued']} user(s) for a new search. Took {stats['seconds']}s.")


def cmd_invite(args, cfg, profile, conn) -> None:
    """Who may create an account while the site is invite-only (SIGNUP_MODE, default invite). People who already have one are not affected."""
    import auth
    if args.action == "add":
        done = auth.add_invites(conn, args.emails, args.note or "")
        log(f"Invited {len(done)}: {', '.join(done)}" if done else "Give at least one email address.")
    elif args.action == "remove":
        log(f"Removed {auth.remove_invites(conn, args.emails)} invite(s). Anyone who already made an account keeps it.")
    else:
        rows = auth.list_invites(conn)
        for r in rows:
            log(f"  {r['email']:40s} {'signed up' if r['joined'] else 'not yet'}{'  ' + r['note'] if r['note'] else ''}")
        log(f"{len(rows)} invite(s), {sum(1 for r in rows if r['joined'])} signed up.")


def cmd_usage(args, cfg, profile, conn) -> None:
    """What the paid calls added up to: for everyone together, and for each person, over the last few days. Counts, and the tokens sent and received."""
    since = (date.today() - timedelta(days=max(1, args.days) - 1)).isoformat()
    anon = db.connect(user=False)
    try:
        log(f"Everyone, since {since}:")
        for r in anon.execute("SELECT day, kind, calls FROM usage_totals WHERE day >= ? ORDER BY day DESC, kind", (since,)).fetchall():
            log(f"  {r['day']}  {r['kind']:8s} {r['calls']:6d} calls")
        for u in anon.execute("SELECT id, email FROM users ORDER BY id").fetchall():
            person = db.connect(user=u["id"])   # each person's rows are private, so they are read as that person
            try:
                rows = person.execute("SELECT day, kind, calls, tokens_in, tokens_out FROM usage WHERE day >= ? ORDER BY day DESC, kind", (since,)).fetchall()
            finally:
                person.close()
            if rows:
                log(f"\n{u['email']}:")
                for r in rows:
                    log(f"  {r['day']}  {r['kind']:8s} {r['calls']:6d} calls  {r['tokens_in']:>10,} tokens in  {r['tokens_out']:>9,} out")
    finally:
        anon.close()


def cmd_rescore(args, cfg, profile, conn) -> None:
    """Admin only (it is a command on the server, with no web page): score one person's jobs again with the model now in config.yaml."""
    import rescore
    code = rescore.run(args.user, redo_all=args.all, limit=args.limit, dry_run=args.dry_run, workers=args.workers, batch=args.batch, log=log)
    if code:
        sys.exit(code)


def cmd_mark(args, cfg, profile, conn) -> None:
    if args.status not in STATUSES:
        sys.exit(f"status must be one of: {', '.join(sorted(STATUSES))}")
    n = db.set_status(conn, args.id, args.status, args.note or "")
    log(f"Updated {n} job(s).")


def off_list_jobs(rows, cfg: dict, include_saved: bool = False) -> list:
    """Jobs whose title no longer fits the titles in the config: not one of `titles`, `gov_titles` or `retail_titles`, or it has one of the
    `exclude_title_words`. Only jobs still marked new (and saved ones with include_saved) are considered; anything applied to, a job
    pasted in by hand and anything already in the Trash is never touched."""
    patterns = (filters.base_titles(cfg.get("titles", [])) + filters.base_titles(cfg.get("gov_titles", []))
                + filters.base_titles(cfg.get("retail_titles", [])))
    exclude = [w.lower() for w in cfg.get("exclude_title_words", [])]
    wanted = ("new", "saved") if include_saved else ("new",)
    return [r for r in rows if r["status"] in wanted and r["source"] != "manual" and not filters.title_ok(r["title"] or "", patterns, exclude)]


def cmd_retitle(args, cfg, profile, conn) -> None:
    """After you change `titles` (or `exclude_title_words`): move the jobs that no longer fit to Saved and park them, so they stay out of the apply
    agent's queue. Nothing is deleted. `python main.py apply --job <id>` still applies to a parked job when you ask for it by name."""
    import apply_agent
    state = apply_agent.load_state()
    rows = [r for r in off_list_jobs(conn.execute("SELECT * FROM jobs ORDER BY score DESC NULLS LAST").fetchall(), cfg, args.include_saved)
            if (state.get(r["id"]) or {}).get("outcome") not in apply_agent.LOCKED]
    if not rows:
        log("Every job in your lists still fits your titles (or is already parked). Nothing to move.")
        return
    log(f"{len(rows)} job(s) no longer fit your titles:")
    for r in rows[:25]:
        log(f"  {r['score'] if r['score'] is not None else '-':>3} | {r['title']} at {r['company']}")
    if len(rows) > 25:
        log(f"  ... and {len(rows) - 25} more")
    if not args.move:
        log("\nNothing was changed. Run again with --move to put them in Saved and keep them out of the apply agent's queue.")
        return
    note = f"Parked {date.today().isoformat()}: the title no longer matches your titles. The apply agent skips it."
    for r in rows:
        db.set_status_exact(conn, r["id"], "saved", note if r["status"] == "new" else "")   # a job you saved yourself keeps its own note
        state[r["id"]] = {"outcome": "parked", "at": apply_agent.now(), "note": note, "company": r["company"], "title": r["title"], "url": r["url"]}
    apply_agent.save_state(state)
    log(f"Moved {len(rows)} job(s) to Saved. The apply agent will leave them out.")


def cmd_experience(args, cfg, profile, conn) -> None:
    """Your experience sheet (experience.yaml in your own folder): make a blank one if you have none, and say what scoring reads from it."""
    import experience
    import userdata
    home = userdata.home(int(args.user) if args.user else conn.user_id)
    target = experience.path(home)
    if not target.exists():
        experience.make(home)
        log(f"Made a blank sheet: {target}\nOpen it, mark each line (the top of the file says how), then run this again.")
        return
    trouble = experience.problem(home)
    if trouble:
        log(f"The sheet cannot be read, so scoring is NOT using it:\n  {trouble}")
        return
    n = experience.counts(home)
    log(f"{target}\n  {n['answered']} skills answered, {n['blank']} left blank (blank ones fall back to your profile), {n['requirements']} requirements answered.")
    sheet = experience.summary(home) or {}
    for key, label in (("years_used_at_work", "Years at work"), ("used_at_work_years_not_given", "Used at work"), ("some_exposure_only", "Some exposure"),
                       ("no_experience", "No experience")):
        got = sheet.get(key)
        if got:
            names = [f"{k} {v:g}" for k, v in got.items()] if isinstance(got, dict) else list(got)
            log(f"  {label} ({len(names)}): {', '.join(names)}")
    if args.show:
        log("\nWhat is added to your profile for scoring:\n" + json.dumps(sheet, indent=1, ensure_ascii=False))
    log("\nScores already given do not change by themselves. To score again with this sheet:  python main.py rescore --user <your id or email> --all")


def cmd_emails(args, cfg, profile, conn) -> None:
    import email_scan
    sys.exit(email_scan.run(conn, cfg, args))


def cmd_apply(args, cfg, profile, conn) -> None:
    import apply_agent
    sys.exit(apply_agent.run(conn, cfg, args))


NEEDS_PROFILE = ("run", "profile")   # the only commands that read profile.json; the web app keeps each person's profile in their own folder


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Find and rank jobs that fit your verified profile.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="fetch, filter, score, and write a report")
    r.add_argument("--no-llm", action="store_true", help="fetch and filter only (no API calls)")
    r.add_argument("--limit", type=int, help="max LLM scoring calls this run")
    iv = sub.add_parser("invite", help="choose who may create an account while sign-ups are invite-only")
    iv.add_argument("action", choices=["add", "remove", "list"])
    iv.add_argument("emails", nargs="*", help="email addresses")
    iv.add_argument("--note", help="a reminder of who this is (shown by `invite list`)")
    us = sub.add_parser("usage", help="what the paid Claude calls added up to, per day and per person")
    us.add_argument("--days", type=int, default=7, help="how many days back (default 7)")
    f = sub.add_parser("fetch", help="read every source once for all users and keep the postings (run daily; see ingest.py)")
    f.add_argument("--no-queue", action="store_true", help="don't mark users as waiting for a new search afterwards")
    f.add_argument("--keep-days", type=int, help="drop postings nobody has listed for this many days (default 14)")
    l = sub.add_parser("list", help="show top scored jobs from the database")
    l.add_argument("--top", type=int, default=20)
    l.add_argument("--min-score", type=int)
    l.add_argument("--profile", help="work on one of your search profiles (its name or number, from the Profile menu on the jobs page) instead of the main one")
    p = sub.add_parser("profile", help="rebuild profile.json from resume.pdf (shows a diff, asks before writing)")
    p.add_argument("--apply", action="store_true", help="write the changes without asking")
    rs = sub.add_parser("rescore", help="admin: score one person's jobs again with the model now in config.yaml (a command on the server only)")
    rs.add_argument("--user", required=True, help="their id or their email")
    rs.add_argument("--dry-run", action="store_true", help="only count the jobs and estimate the cost; change nothing")
    rs.add_argument("--all", action="store_true", help="also jobs already scored with this model")
    rs.add_argument("--limit", type=int, help="only the best-scoring N jobs this time (run it again for the next ones)")
    rs.add_argument("--workers", type=int, help="calls made at the same time (default: scoring.workers in config.yaml)")
    rs.add_argument("--batch", action="store_true", help="use the Batch API: half the price, answers in minutes to hours. Safe to stop; run it again to collect (needs an API key: not with claude_backend: plan)")
    m = sub.add_parser("mark", help="update a job's status in the tracker")
    m.add_argument("id", help="job id or any unique fragment of it")
    m.add_argument("status")
    m.add_argument("note", nargs="?")
    em = sub.add_parser("emails", help="read your Gmail (read-only) and mark the jobs on your tracker that rejected you")
    em.add_argument("--dry-run", action="store_true", help="show what would be marked and change nothing")
    em.add_argument("--days", type=int, help="how many days of mail to read (default: back to your oldest open application, at most 120)")
    em.add_argument("--max", type=int, help="read at most this many emails (default 1500)")
    d = sub.add_parser("discover", help="find job boards by company name (Greenhouse, Lever, Ashby, SmartRecruiters)")
    d.add_argument("names", nargs="*", help="company names")
    d.add_argument("--file", help="text file with one company name per line")
    d.add_argument("--add", action="store_true", help="save the boards it finds")
    c = sub.add_parser("crawl", help="find company boards in bulk from Common Crawl's public index (Greenhouse, Workday, ...)")
    c.add_argument("--systems", help="comma-separated platforms (default: all). Choices: greenhouse, lever, ashby, smartrecruiters, "
                                     "workable, recruitee, bamboohr, rippling, gem, personio, workday")
    c.add_argument("--crawls", type=int, default=4, help="how many recent Common Crawl crawls to read (default 4)")
    c.add_argument("--keep-all", action="store_true", help="keep every live board, not only those with a posting matching your titles")
    c.add_argument("--recheck", action="store_true", help="ask boards that were checked recently again")
    c.add_argument("--add", action="store_true", help="save the boards it finds")
    sub.add_parser("reformat", help="restore the formatting of postings stored as plain text (the viewer also does this in the background)")
    w = sub.add_parser("workday-add", help="add a Workday careers site from its web address (or many, with --file)")
    w.add_argument("url", nargs="?", help="any page address on the company's Workday careers site")
    w.add_argument("--file", help="a text file with one site per line: `https://...` or `Company Name | https://...` (# starts a comment)")
    w.add_argument("--name", help="label to show for the company (for the single address given)")
    w.add_argument("--gov", action="store_true", help="a government employer (state, city, university): also search it with gov_titles")
    w.add_argument("--retail", action="store_true", help="a retailer: also search it with retail_titles (store, warehouse and other hourly jobs)")
    cc = sub.add_parser("claude-check", help="say whether Claude calls use your API key or your Claude plan, and with the plan make one tiny request to prove it works")
    cc.add_argument("--no-call", action="store_true", help="only check that Claude Code is installed and signed in; make no request")
    ap_ = sub.add_parser("apply", help="open the report's jobs one by one in Chrome, fill in each application, stop before Submit for your review, then log it in the tracker")
    ap_.add_argument("--limit", type=int, help="most applications to finish this session (default: apply.max_applications in config.yaml, 10)")
    ap_.add_argument("--min-score", type=int, help="only jobs scoring at least this (default: report_min_score)")
    ap_.add_argument("--job", help="apply to one job only: part of its ID from the report")
    ap_.add_argument("--model", help="work from this scoring model's report: a name or part of one, such as opus or sonnet (default: apply.report_model, else the model shown in the app)")
    ap_.add_argument("--no-tailor", action="store_true", help="use your base resume.pdf; do not make a tailored resume and cover letter first")
    ap_.add_argument("--dry-run", action="store_true", help="only list the jobs it would work on, in order")
    ap_.add_argument("--no-panel", action="store_true", help="no control-panel page; use the keyboard (g, s, d, f, l, a, q) instead")
    ap_.add_argument("--autopilot", action="store_true", help="start in autopilot: do not wait for the Apply button before each job")
    ap_.add_argument("--no-open", action="store_true", help="start the control panel but do not open it in your browser")
    ap_.add_argument("--company", action="append", help="only jobs at this company (repeat for several; whole words, any case)")
    ap_.add_argument("--not-company", action="append", help="never jobs at this company (repeat for several)")
    ap_.add_argument("--title", action="append", help="only jobs whose title has this word, such as analyst (repeat for several: any one will do)")
    ap_.add_argument("--not-title", action="append", help="never jobs whose title has this word (repeat for several)")
    ap_.add_argument("--location", action="append", help="only jobs in this place, such as Texas or Austin (repeat for several: any one will do)")
    ap_.add_argument("--not-location", action="append", help="never jobs in this place (repeat for several)")
    ap_.add_argument("--remote-only", action="store_true", help="only remote jobs")
    ap_.add_argument("--saved-filters", action="store_true", help="use the filters saved on the Agent tab for this profile (the Run agent button does this)")
    ap_.add_argument("--profile", help="apply for one of your search profiles (its name or number, from the Profile menu on the jobs page) instead of the main one")
    rt = sub.add_parser("retitle", help="after you change `titles`: list (and with --move, put in Saved) the jobs whose titles no longer fit, so the apply agent skips them")
    rt.add_argument("--move", action="store_true", help="actually move them to Saved and keep them out of the apply queue (without it, only list them)")
    rt.add_argument("--include-saved", action="store_true", help="also park jobs you already saved for later (by default only new ones are moved)")
    rt.add_argument("--profile", help="work on one of your search profiles (its name or number, from the Profile menu on the jobs page) instead of the main one")
    ex = sub.add_parser("experience", help="your experience sheet (experience.yaml): make a blank one, or show what scoring reads from it")
    ex.add_argument("--user", help="the account's number (default: your own)")
    ex.add_argument("--show", action="store_true", help="also print exactly what is added to the profile for scoring")
    sub.add_parser("apply-check", help="test the apply agent's pieces (Claude sign-in, applicant.yaml, resume, Chrome connection) without applying to anything")
    sub.add_parser("apply-stop", help="tell a running `apply` to stop (from another window)")
    args = ap.parse_args()

    if not (ROOT / "config.yaml").exists():
        sys.exit("config.yaml not found. Copy config.example.yaml to config.yaml, then edit it (see the README).")
    if args.cmd in NEEDS_PROFILE and not (ROOT / "profile.json").exists():
        sys.exit("profile.json not found. Copy profile.example.json to profile.json and fill in the facts a resume can't "
                 "show (citizenship, clearance, do_not_assume), then run: python main.py profile")
    load_env()
    if args.cmd == "claude-check":      # needs no database
        sys.exit(cmd_claude_check(args))
    if args.cmd in ("apply-check", "apply-stop"):      # need no database either
        import apply_agent
        import tailor
        sys.exit(apply_agent.check({"apply": tailor.config_value("apply", {})}) if args.cmd == "apply-check" else apply_agent.stop_request())
    conn = db.connect()
    if getattr(args, "profile", None):       # a search profile is a hidden account of this one (see profiles.py): work as it
        import profiles
        items = profiles.list_profiles(conn, conn.user_id)
        pid = profiles.resolve(conn, conn.user_id, args.profile)
        if pid is None:
            sys.exit(f"There is no profile called {args.profile!r}. Yours are: {', '.join(p['name'] for p in items)}.")
        if pid != conn.user_id:
            conn.close()
            conn = db.connect(user=pid)
        log(f"Working on the profile {next(p['name'] for p in items if p['id'] == pid)!r}.")
    cfg = discovery.load_config(ROOT, conn)
    profile = json.loads((ROOT / "profile.json").read_text(encoding="utf-8")) if (ROOT / "profile.json").exists() else {}
    # Every command takes the same four arguments, even those that ignore some of them.
    {"run": cmd_run, "list": cmd_list, "mark": cmd_mark, "profile": cmd_profile,
     "discover": cmd_discover, "workday-add": cmd_workday_add, "crawl": cmd_crawl, "reformat": cmd_reformat,
     "fetch": cmd_fetch, "invite": cmd_invite, "usage": cmd_usage, "rescore": cmd_rescore, "apply": cmd_apply, "emails": cmd_emails, "retitle": cmd_retitle, "experience": cmd_experience}[args.cmd](args, cfg, profile, conn)


if __name__ == "__main__":
    main()
