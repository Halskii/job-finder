"""Fetch job postings from public job-board APIs (Greenhouse, Lever, Ashby, Workday, SmartRecruiters) and the Remotive feed.

Only public endpoints that the boards themselves expose are used. No logins, no scraping of
sites that forbid it. Every fetcher returns a list of Job objects and never raises on a bad slug.
"""
from __future__ import annotations

import html
from html.parser import HTMLParser
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import requests

UA = {"User-Agent": "job-finder/0.1 (personal job search tool; github.com/Halskii/job-finder)"}   # names the project, as crawl.py's does; one retailer's server turns away the shorter form
TIMEOUT = 30


@dataclass
class Job:
    id: str
    source: str
    company: str
    title: str
    location: str
    url: str
    posted: str | None = None          # ISO date string when known
    description: str = ""
    pay_min: int | None = None
    pay_max: int | None = None
    pay_unit: str = "year"            # "year", or "hour" when the posting gives an hourly rate (then pay_min / pay_max are dollars per hour)
    detail: dict = field(default_factory=dict)   # fetcher-private data (e.g. Workday detail URL)


# ----------------------------------------------------------------------------- helpers
class _Markdown(HTMLParser):
    """HTML to light Markdown: headings as '## ' / '### ', list items as '- ', bold as '**', paragraphs separated by a blank line.
    Links, images, tables, colours and fonts are dropped and only their text stays."""
    HEADINGS = {"h1": "## ", "h2": "## ", "h3": "### ", "h4": "### ", "h5": "### ", "h6": "### "}
    PARAGRAPHS = {"p", "ul", "ol", "table", "blockquote", "pre"}   # a blank line before and after
    LINES = {"div", "section", "article", "header", "footer", "tr"}   # a line break before and after

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0    # inside <script> or <style>
        self.depth = 0   # list nesting
        self.li = 0      # inside a list item
        self.bold = 0    # nesting of <b> / <strong>

    def newlines(self, n: int) -> None:
        tail = "".join(self.out[-3:])
        have = len(tail) - len(tail.rstrip("\n"))
        if self.out and have < n:
            self.out.append("\n" * (n - have))

    def space(self) -> None:
        if self.out and self.out[-1][-1:] not in "\n ":
            self.out.append(" ")

    def handle_starttag(self, tag, attrs) -> None:
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in self.HEADINGS:
            self.newlines(2)
            self.out.append(self.HEADINGS[tag])
        elif tag in ("ul", "ol"):
            self.depth += 1
            self.newlines(1 if self.depth > 1 else 2)
        elif self.li and (tag in self.PARAGRAPHS or tag in self.LINES):   # <li><div><p>text</p></div></li> is still one bullet
            self.space()
        elif tag in self.PARAGRAPHS:
            self.newlines(2)
        elif tag in self.LINES:
            self.newlines(1)
        elif tag == "br":
            self.out.append("\n")
        elif tag == "li":
            self.li += 1
            self.newlines(1)
            self.out.append("  " * max(self.depth - 1, 0) + "- ")
        elif tag in ("strong", "b"):
            self.bold += 1
            if self.bold == 1:   # <b><strong>text</strong></b> is one bold, not two
                self.out.append("**")

    def handle_endtag(self, tag) -> None:
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag in self.HEADINGS:
            self.newlines(2)
        elif tag in ("ul", "ol"):
            self.depth = max(0, self.depth - 1)
            self.newlines(1 if self.depth else 2)
        elif tag == "li":
            self.li = max(0, self.li - 1)
            self.newlines(1)
        elif self.li and (tag in self.PARAGRAPHS or tag in self.LINES):
            self.space()
        elif tag in self.PARAGRAPHS:
            self.newlines(2)
        elif tag in self.LINES:
            self.newlines(1)
        elif tag in ("strong", "b") and self.bold:
            self.bold -= 1
            if not self.bold:
                self.out.append("**")

    def handle_data(self, data) -> None:
        if self.skip:
            return
        text = re.sub(r"\s+", " ", data.replace("\xa0", " "))
        prev = self.out[-1][-1:] if self.out else "\n"
        if prev in "\n " and text.startswith(" "):
            text = text.lstrip(" ")
        if text:
            self.out.append(text)

    def markdown(self) -> str:
        text = "".join(self.out)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\*\*\s*\*\*", " ", text)                     # empty bold
        text = re.sub(r"^\s*\*\*\s*$", "", text, flags=re.M)            # a bold marker left alone on a line
        lines = []
        for line in text.split("\n"):
            if line.startswith("#"):
                line = line.replace("**", "")                           # a heading is already bold
            if re.fullmatch(r"\s*(#+|-)\s*", line):                     # an empty heading or list item
                line = ""
            elif not re.match(r" *- ", line):                           # no stray indent, except a nested bullet's
                line = line.lstrip(" ")
            lines.append(line)
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def strip_html(text: str, plain: bool = False) -> str:
    """A posting's HTML as light Markdown (headings, bullets, bold, paragraphs), so the viewer can show it the way the
    original was laid out. Text with no tags in it keeps its own line breaks. `plain=True` drops all of that, for the short
    snippets some job APIs return (they put the search terms in bold, which is not the posting's own formatting)."""
    text = html.unescape(text or "")
    if "<" not in text:
        text = re.sub(r"[ \t]+", " ", text)
        return re.sub(r"\n\s*\n+", "\n\n", text).strip()
    parser = _Markdown()
    parser.feed(text)
    parser.close()
    out = parser.markdown()
    return re.sub(r"(?m)^(#+ |\s*- )", "", out).replace("**", "") if plain else out


_AMOUNT = r"(\d{2,3}(?:,\d{3})+(?:\.\d{2})?|\d{2,3}(?:\.\d+)?\s?[kK])"   # $120,000 or $120,000.00 or $120k
PAY_RE = re.compile(r"\$\s?" + _AMOUNT + r"\s*(?:-|–|—|to)\s*\$?\s?" + _AMOUNT)


def _amount(s: str) -> int:
    s = s.replace(",", "").replace(" ", "").lower()
    return int(float(s[:-1]) * 1000) if s.endswith("k") else int(float(s))


def extract_pay(text: str) -> tuple[int | None, int | None]:
    """Find the first plausible annual salary range like $120,000 - $160,000 or $120k-$160k."""
    for m in PAY_RE.finditer((text or "").replace("**", "")):
        lo, hi = _amount(m.group(1)), _amount(m.group(2))
        if 30_000 <= lo <= hi <= 1_000_000:
            return lo, hi
    return None, None


HOURS_PER_YEAR = 2080   # a full-time year, used to compare an hourly rate with a yearly minimum
_RATE = r"(\d{1,3}(?:\.\d{1,2})?)"
_PER_HOUR = r"(?:/\s?(?:hr|hour)\b|\s*(?:per|an|a)\s+hour\b|\s*hourly\b)"
HOURLY_RANGE_RE = re.compile(r"\$\s?" + _RATE + r"\s*(?:" + _PER_HOUR + r")?\s*(?:-|\u2013|\u2014|to)\s*\$?\s?" + _RATE + r"\s*" + _PER_HOUR, re.I)
HOURLY_ONE_RE = re.compile(r"\$\s?" + _RATE + r"\s*" + _PER_HOUR, re.I)


def extract_hourly(text: str) -> tuple[float | None, float | None]:
    """Find an hourly rate like $40/hr-45/hr, $50 - $65 per hour, or $22.50 an hour. A single rate comes back as both ends."""
    t = re.sub(r"\s*USD\b", "", (text or "").replace("**", ""), flags=re.I)
    found = [(float(m.group(1)), float(m.group(2))) for m in HOURLY_RANGE_RE.finditer(t)]
    found += [(float(m.group(1)),) * 2 for m in HOURLY_ONE_RE.finditer(t)]
    for lo, hi in found:
        if 7 <= lo <= hi <= 500:
            return (int(lo) if lo == int(lo) else lo), (int(hi) if hi == int(hi) else hi)
    return None, None


def fill_pay(job) -> None:
    """If a posting listed no yearly pay but gives an hourly rate, store the hourly rate (and mark the unit)."""
    if job.pay_min is None and job.pay_max is None:
        lo, hi = extract_hourly(job.description)
        if lo is not None:
            job.pay_min, job.pay_max, job.pay_unit = lo, hi, "hour"


def format_pay(lo, hi, unit: str = "year") -> str:
    """Pay for people to read: '$92,000 - $147,000', '$40 - $45 / hr', or '' when the posting did not list any."""
    def one(v) -> str:
        return f"${v:,.2f}" if isinstance(v, float) and v != int(v) else f"${int(v):,}"
    parts = [one(v) for v in dict.fromkeys(v for v in (lo, hi) if v)]
    return (" - ".join(parts) + (" / hr" if unit == "hour" else "")) if parts else ""


NOT_DISCLOSED = "Salary Non-Disclosed"


def pay_label(lo, hi, unit: str = "year") -> str:
    """Pay as shown to a person: the figures, or 'Salary Non-Disclosed' when the posting gave none."""
    return format_pay(lo, hi, unit) or NOT_DISCLOSED


_local = threading.local()

# ----------------------------------------------------------------------------- one server at a time, politely, and never giving up early
HOST_LIMIT = 8                      # requests in flight to one server at most, across every thread (config.yaml `host_workers`)
RETRY_STATUS = (429, 502, 503, 504)   # "slow down" and "busy right now": wait and ask again instead of losing the board for the day
RETRY_WAITS = (2.0, 5.0, 12.0)      # seconds before the 2nd, 3rd and 4th try when the server names no wait of its own
MAX_RETRY_AFTER = 60.0              # the longest wait a server may ask for; a longer one is cut to this
NETWORK_RETRIES = 1                 # a dropped connection or a timeout is tried once more
MIN_HOST_LIMIT = 2                  # a server that keeps saying "slow down" still gets this many requests at once (each waits its turn)
# Companies on these platforms each have an address of their own, but the platform counts one visitor's requests together: one gate for all.
SHARED = {".recruitee.com": ("recruitee.com", 3, 0.0),      # address ending -> (the gate's name, requests at once, seconds between requests)
          "apply.workable.com": ("apply.workable.com", 1, 1.0)}      # Workable answers 429 to anything faster than about one request a second
GAP_AFTER_WARNING = 0.5             # once a server has said "slow down", its requests are also spaced at least this far apart


class _Gate:
    """Counts the requests in flight to one server. When the server says to slow down (429 / 503), nobody asks it again until the
    wait is over, and from then on it gets half as many requests at once."""

    def __init__(self, limit: int, gap: float = 0.0):
        self.cond = threading.Condition()
        self.limit, self.active, self.wait_until, self.gap = max(1, int(limit)), 0, 0.0, float(gap)
        self.refusing = False          # it kept saying "slow down" through every retry: later requests are asked once, without the waits

    def enter(self) -> None:
        with self.cond:
            while True:
                now = time.monotonic()
                left = self.wait_until - now
                if left <= 0 and self.active < self.limit:
                    self.active += 1
                    if self.gap:
                        self.wait_until = now + self.gap          # the next request to this server starts no sooner than this
                    return
                self.cond.wait(timeout=min(left, 1.0) if left > 0 else 1.0)

    def leave(self) -> None:
        with self.cond:
            self.active -= 1
            self.cond.notify()

    def slow_down(self, wait: float) -> None:
        with self.cond:
            now = time.monotonic()
            if now >= self.wait_until:          # several answers from one burst count as one warning, not one each
                self.limit = max(min(MIN_HOST_LIMIT, self.limit), self.limit // 2)
            self.gap = max(self.gap, GAP_AFTER_WARNING)
            self.wait_until = max(self.wait_until, now + wait)


_gates: dict[str, _Gate] = {}
_gates_guard = threading.Lock()
pushbacks: dict[str, int] = {}      # server -> how many times it said to slow down since reset_gates (for the fetch's summary)
refused: set[str] = set()           # servers that still said "slow down" after every retry: their sources were skipped this time


def reset_gates(limit: int | None = None) -> None:
    """Forget what earlier runs learned about each server, and set how many requests one server gets at once. Called when a fetch starts."""
    global HOST_LIMIT
    with _gates_guard:
        if limit:
            HOST_LIMIT = max(1, int(limit))
        _gates.clear()
        pushbacks.clear()
        refused.clear()


def _gate(host: str) -> _Gate:
    limit, gap = HOST_LIMIT, 0.0
    for ending, (name, cap, pause) in SHARED.items():
        if host.endswith(ending):
            host, limit, gap = name, min(cap, HOST_LIMIT), pause
    with _gates_guard:
        gate = _gates.get(host)
        if gate is None:
            gate = _gates[host] = _Gate(limit, gap)
        return gate


def _retry_after(response) -> float | None:
    """The wait a server asked for in its Retry-After header, in seconds, when it gave a number."""
    try:
        return min(MAX_RETRY_AFTER, max(0.0, float(response.headers.get("Retry-After", ""))))
    except (TypeError, ValueError):
        return None


class _Session(requests.Session):
    """Every request any reader makes goes through here. One server never has more than HOST_LIMIT requests in flight; a "slow down"
    or "busy" answer is waited out and asked again (up to len(RETRY_WAITS) times) rather than costing the source its postings; and a
    dropped connection or timeout is tried once more. Any other answer, good or bad, goes back to the caller unchanged."""

    def request(self, method, url, **kw):
        host = urlsplit(str(url)).netloc.lower()
        gate = _gate(host)
        for ending, (name, *_) in SHARED.items():
            host = name if host.endswith(ending) else host
        network_tries = 0
        tries = 1 if gate.refusing else len(RETRY_WAITS) + 1      # a server that is turning everything away is not waited on again and again
        for attempt in range(tries):
            while True:
                gate.enter()
                try:
                    response = super().request(method, url, **kw)
                    break
                except (requests.ConnectionError, requests.Timeout):
                    network_tries += 1
                    if network_tries > NETWORK_RETRIES:
                        raise
                finally:
                    gate.leave()
                time.sleep(1.0)
            if response.status_code != 429:
                gate.refusing = False
            if response.status_code not in RETRY_STATUS or attempt == tries - 1:
                if response.status_code == 429 and tries > 1:
                    gate.refusing = True
                    with _gates_guard:
                        refused.add(host)
                return response
            wait = _retry_after(response)
            wait = RETRY_WAITS[attempt] if wait is None else max(wait, 0.5)
            response.close()
            if response.status_code == 429:          # the server is counting our requests: fewer at once from here on
                gate.slow_down(wait)
                with _gates_guard:
                    pushbacks[host] = pushbacks.get(host, 0) + 1
            else:
                time.sleep(wait)
        return response


def _session() -> requests.Session:
    """One HTTP session per thread. It keeps the connection to a server open, so the next request to the same server skips
    the connection and TLS handshake (a large share of the time for a small JSON request)."""
    if not hasattr(_local, "session"):
        _local.session = _Session()
        _local.session.headers.update(UA)
    return _local.session


# ----------------------------------------------------------------------------- postings whose text is already stored
def use_known(known) -> None:
    """For the thread that calls it: the ids of the postings already stored with their text (or None). A reader working in that thread
    then skips turning those postings' HTML into text, which is most of the work of reading a board and would be thrown away when the
    posting is stored (a stored text is never replaced). Only the fetch sets this, and only in its own reader threads."""
    _local.known = known


def have_text(job_id: str) -> bool:
    """True when this posting's text is already stored, so there is no need to build it again."""
    known = getattr(_local, "known", None)
    return known is not None and job_id in known


def _get(url: str, **kw):
    r = _session().get(url, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r.json()


def _iso_from_ms(ms) -> str | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------------------- Greenhouse
def fetch_greenhouse(slug: str) -> list[Job]:
    data = _get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", params={"content": "true"})
    jobs = []
    for j in data.get("jobs", []):
        job_id = f"gh:{slug}:{j['id']}"
        desc = "" if have_text(job_id) else strip_html(j.get("content", ""))
        lo, hi = extract_pay(desc) if desc else (None, None)
        jobs.append(Job(
            id=job_id, source="greenhouse", company=slug,
            title=j.get("title", ""), location=(j.get("location") or {}).get("name", ""),
            url=j.get("absolute_url", ""), posted=(j.get("first_published") or j.get("updated_at") or "")[:10] or None,
            description=desc, pay_min=lo, pay_max=hi,
        ))
    return jobs


# ----------------------------------------------------------------------------- Lever
def fetch_lever(slug: str) -> list[Job]:
    data = _get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
    jobs = []
    for j in data:
        job_id = f"lv:{slug}:{j['id']}"
        known = have_text(job_id)
        desc = "" if known else strip_html(j.get("description", "")) or j.get("descriptionPlain") or ""
        for lst in ([] if known else j.get("lists", []) or []):
            desc += "\n\n### " + (lst.get("text") or "").strip(": ") + "\n\n" + strip_html(lst.get("content", ""))
        lo = hi = None
        sr = j.get("salaryRange") or {}
        if sr.get("min") and sr.get("max") and (sr.get("interval") or "").lower().startswith("per-year"):
            lo, hi = int(sr["min"]), int(sr["max"])
        if lo is None and not known:
            lo, hi = extract_pay(desc)
        cats = j.get("categories") or {}
        jobs.append(Job(
            id=job_id, source="lever", company=slug,
            title=j.get("text", ""), location=cats.get("location") or "",
            url=j.get("hostedUrl", ""), posted=_iso_from_ms(j.get("createdAt")),
            description=desc.strip(), pay_min=lo, pay_max=hi,
        ))
    return jobs


# ----------------------------------------------------------------------------- Ashby
def fetch_ashby(slug: str) -> list[Job]:
    data = _get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", params={"includeCompensation": "true"})
    jobs = []
    for j in data.get("jobs", []):
        job_id = f"ab:{slug}:{j['id']}"
        known = have_text(job_id)
        desc = "" if known else strip_html(j.get("descriptionHtml", "")) or j.get("descriptionPlain") or ""
        lo = hi = None
        for comp in (j.get("compensation") or {}).get("summaryComponents", []) or []:
            if (comp.get("compensationType") or "").lower() == "salary" and (comp.get("interval") or "").lower().startswith("1 year"):
                if comp.get("minValue") and comp.get("maxValue"):
                    lo, hi = int(comp["minValue"]), int(comp["maxValue"])
        if lo is None and not known:
            lo, hi = extract_pay(desc)
        loc = j.get("location") or ""
        if j.get("isRemote") and "remote" not in loc.lower():
            loc = f"{loc} (Remote)".strip()
        jobs.append(Job(
            id=job_id, source="ashby", company=slug,
            title=j.get("title", ""), location=loc, url=j.get("jobUrl", ""),
            posted=(j.get("publishedAt") or "")[:10] or None,
            description=desc, pay_min=lo, pay_max=hi,
        ))
    return jobs


# ----------------------------------------------------------------------------- Workday
def workday_posted(text: str, today: date | None = None) -> str | None:
    """An approximate ISO date from the list's 'Posted 5 Days Ago' / 'Posted Today' / 'Posted 30+ Days Ago'. It lets old postings
    be dropped before their full text is fetched. 'Posted 30+' becomes 31 days ago: older than a 30-day limit, but not
    claiming to know how old. The exact date from the full posting replaces this one."""
    today = today or date.today()
    t = (text or "").lower()
    if "today" in t:
        days = 0
    elif "yesterday" in t:
        days = 1
    else:
        m = re.search(r"(\d+)(\+?)\s*days?", t)
        if not m:
            return None
        days = int(m.group(1)) + (1 if m.group(2) else 0)
    return (today - timedelta(days=days)).isoformat()


WHOLE_LIST_FROM = 6     # with this many search words or more, first ask how many postings a Workday site has in all


def _title_words(terms: list[str]) -> set[str]:
    return {w for t in terms for w in re.findall(r"[a-z0-9+#]+", t.lower())}


def fetch_workday(entry: dict, search_terms: list[str], max_pages: int, delay: float) -> list[Job]:
    """List jobs via the same JSON endpoint the Workday career site uses. Details are filled in later,
    and only for postings that pass the title filter (see fill_workday_detail)."""
    host, tenant, site, name = entry["host"], entry["tenant"], entry["site"], entry.get("name", entry["tenant"])
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    seen: dict[str, Job] = {}
    wanted, words = search_terms, None
    if len(search_terms) >= WHOLE_LIST_FROM:
        # Most sites are small: reading their whole list takes fewer requests than searching it for every word, and misses nothing. Only the
        # titles that share a word with the search words are kept. The size is on the first page of an empty search.
        r = _session().post(f"{base}/jobs", json={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""}, timeout=TIMEOUT)
        r.raise_for_status()
        size = r.json().get("total") or 0
        if not size:
            return []
        time.sleep(delay)
        if size <= 20 * len(search_terms):
            wanted, words, max_pages = [""], _title_words(search_terms), len(search_terms)
    for term in wanted:
        total = None
        for page in range(max_pages):
            body = {"appliedFacets": {}, "limit": 20, "offset": page * 20, "searchText": term}
            r = _session().post(f"{base}/jobs", json=body, timeout=TIMEOUT)
            r.raise_for_status()
            data = r.json()
            postings = data.get("jobPostings", [])
            if not postings:
                break
            if page == 0:
                total = data.get("total")   # Workday reports the total on the first page only
            for p in postings:
                path = p.get("externalPath", "")
                if not path or path in seen or (words is not None and not words & _title_words([p.get("title") or ""])):
                    continue
                seen[path] = Job(
                    id=f"wd:{tenant}:{path.rsplit('_', 1)[-1] or path}", source="workday", company=name,
                    title=p.get("title", ""), location=p.get("locationsText", ""),
                    url=f"https://{host}/en-US/{site}{path}", posted=workday_posted(p.get("postedOn", "")),
                    detail={"api": f"{base}{path}", **({"gov": True} if entry.get("gov") else {}), **({"retail": True} if entry.get("retail") else {})},
                )
            time.sleep(delay)
            if len(postings) < 20 or (total is not None and (page + 1) * 20 >= total):
                break   # that was the last page; don't ask for an empty one
    return list(seen.values())


def fill_workday_detail(job: Job) -> None:
    info = _get(job.detail["api"]).get("jobPostingInfo", {})
    job.description = strip_html(info.get("jobDescription", ""))
    job.posted = (info.get("startDate") or "")[:10] or job.posted
    # The list only says "6 Locations" for a multi-location posting. The real places are in the detail, and the location
    # filters need them: a "2 Locations" job can turn out to be in Australia, or in California.
    places = [p for p in [info.get("location"), *(info.get("additionalLocations") or [])] if p]
    if places and (not job.location or re.fullmatch(r"\d+ Locations?", job.location)):
        job.location = "; ".join(places)
    job.pay_min, job.pay_max = extract_pay(job.description)


# ----------------------------------------------------------------------------- SmartRecruiters
SR_PAGE = 100
SR_MAX = 500   # per company; the list is already limited to US postings
# api.smartrecruiters.com/robots.txt reads "User-agent: * / Disallow: /" (only LinkedIn's crawler is let in), so programs stay out. While this is
# False nothing here asks that host: the list and the posting reader refuse, and the crawl, `discover` and the platform list leave it out.
SMARTRECRUITERS_ALLOWED = False


def _smartrecruiters_check() -> None:
    if not SMARTRECRUITERS_ALLOWED:
        raise PermissionError("api.smartrecruiters.com/robots.txt does not allow programs, so SmartRecruiters is not read")


def fetch_smartrecruiters(slug: str) -> list[Job]:
    """List a company's US postings. The list has no description, so details are filled in later and only
    for postings that pass the title filter (see fill_detail). An unknown company id returns an empty list."""
    _smartrecruiters_check()
    jobs: list[Job] = []
    offset = 0
    while offset < SR_MAX:
        data = _get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                    params={"limit": SR_PAGE, "offset": offset, "country": "us"})
        page = data.get("content", [])
        for p in page:
            loc = p.get("location") or {}
            where = loc.get("fullLocation") or ", ".join(x for x in (loc.get("city"), loc.get("region")) if x)
            if loc.get("remote") and "remote" not in where.lower():
                where = f"{where} (Remote)".strip()
            company = (p.get("company") or {}).get("name") or slug
            jobs.append(Job(
                id=f"sr:{slug.lower()}:{p['id']}", source="smartrecruiters", company=company,
                title=p.get("name", ""), location=where,
                url=f"https://jobs.smartrecruiters.com/{slug}/{p['id']}",
                posted=(p.get("releasedDate") or "")[:10] or None,
                detail={"api": f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{p['id']}"},
            ))
        offset += SR_PAGE
        if not page or offset >= data.get("totalFound", 0):
            break
    return jobs


def fill_smartrecruiters_detail(job: Job) -> None:
    _smartrecruiters_check()
    info = _get(job.detail["api"])
    sections = (info.get("jobAd") or {}).get("sections") or {}
    parts = [strip_html((sections.get(k) or {}).get("text", ""))
             for k in ("jobDescription", "qualifications", "additionalInformation")]
    job.description = "\n\n".join(p for p in parts if p)
    job.posted = (info.get("releasedDate") or "")[:10] or job.posted
    job.url = info.get("postingUrl") or job.url
    job.pay_min, job.pay_max = extract_pay(job.description)


# Sources whose list call has no description. Each maps to a function that fetches the full posting and raises on
# failure. gov_sources.py registers its own entry when imported.
DETAIL_FILLERS = {"workday": fill_workday_detail, "smartrecruiters": fill_smartrecruiters_detail}


def fill_detail(job: Job) -> None:
    DETAIL_FILLERS[job.source](job)


# ----------------------------------------------------------------------------- Remotive (feed)
def fetch_remotive(categories: list[str]) -> list[Job]:
    """Remotive's public feed of remote jobs. Their terms ask for a link back to the Remotive page and a mention
    of Remotive as the source (both kept: Job.url is the Remotive page, Job.source is 'remotive') and no more
    than about four requests a day (main.py enforces a minimum gap between fetches)."""
    seen: dict[int, Job] = {}
    for cat in categories:
        data = _get("https://remotive.com/api/remote-jobs", params={"category": cat})
        for j in data.get("jobs", []):
            if j["id"] in seen:
                continue
            desc = strip_html(j.get("description", ""))
            lo, hi = extract_pay(j.get("salary") or "")
            if lo is None:
                lo, hi = extract_pay(desc)
            seen[j["id"]] = Job(
                id=f"rm:{j['id']}", source="remotive", company=j.get("company_name", ""),
                title=j.get("title", ""), location=j.get("candidate_required_location") or "Remote",
                url=j.get("url", ""), posted=(j.get("publication_date") or "")[:10] or None,
                description=desc, pay_min=lo, pay_max=hi,
            )
    return list(seen.values())

