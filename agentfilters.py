"""The filters for one run of the apply agent: which companies, job titles and places it may work on, and how many per company.

They narrow the agent's queue only; the report and the Matches list are not changed. They are saved per search profile (agent_filters.json in the
profile's folder, set on the Agent tab) and can be given on the command line (`python main.py apply --company Stripe --title analyst`).

Matching is on whole words, ignoring case: "Meta" is not "Metabase", "TX" is not "Texas" (list both). A job title term matches at the start of a
word, so "engineer" also finds "Engineering Manager" and "analyst" finds "Analysts".
"""
from __future__ import annotations

import json
import re
from collections import Counter

LISTS = ("companies_only", "companies_never", "title_words", "title_exclude", "locations_only", "locations_exclude")
DEFAULTS = {"companies_only": [], "companies_never": [], "title_words": [], "title_exclude": [], "locations_only": [], "locations_exclude": [],
            "remote_only": False, "min_score": None, "max_per_company": 0, "limit": 10}
FILE = "agent_filters.json"


def _list(values, max_items: int = 50, max_len: int = 60) -> list[str]:
    if isinstance(values, str):
        values = re.split(r"[\n,;]", values)
    out, seen = [], set()
    for v in values if isinstance(values, list) else []:
        s = re.sub(r"\s+", " ", str(v or "")).strip()[:max_len]
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
        if len(out) >= max_items:
            break
    return out


def _int(value, low: int, high: int, default):
    if value is None or isinstance(value, bool) or str(value).strip() == "":
        return default
    try:
        return max(low, min(high, int(float(value))))
    except (TypeError, ValueError, OverflowError):
        return default


def clean(data) -> dict:
    """A filter set with every field present and sane, from anything (a saved file, a request body)."""
    data = data if isinstance(data, dict) else {}
    out = {k: _list(data.get(k)) for k in LISTS}
    out["remote_only"] = data.get("remote_only") is True
    out["min_score"] = _int(data.get("min_score"), 0, 100, None)
    out["max_per_company"] = _int(data.get("max_per_company"), 0, 50, 0)
    out["limit"] = _int(data.get("limit"), 1, 200, 10)
    return out


def path_for(user_id: int):
    import userdata
    return userdata.BASE / str(int(user_id)) / FILE


def load(user_id) -> dict:
    """This profile's saved filters (all empty when it has none). Reads the file without making the folder."""
    try:
        return clean(json.loads(path_for(user_id).read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return clean({})


def save(user_id: int, data) -> dict:
    import userdata
    userdata.home(user_id)            # makes the folder
    f = clean(data)
    path_for(user_id).write_text(json.dumps(f, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return f


def active(f: dict) -> bool:
    """True when the filters narrow anything (the number of applications to make does not count)."""
    return any(f.get(k) for k in (*LISTS, "remote_only", "max_per_company")) or f.get("min_score") is not None


def describe(f: dict) -> list[str]:
    """The filters in words, one line each, for the run's log and the Agent tab."""
    out = []
    for key, label in (("companies_only", "only companies"), ("companies_never", "never companies"), ("title_words", "title has one of"),
                       ("title_exclude", "title has none of"), ("locations_only", "only places"), ("locations_exclude", "never places")):
        if f.get(key):
            out.append(f"{label}: {', '.join(f[key])}")
    if f.get("remote_only"):
        out.append("remote jobs only")
    if f.get("min_score") is not None:
        out.append(f"score at least {f['min_score']}")
    if f.get("max_per_company"):
        out.append(f"at most {f['max_per_company']} per company")
    return out


def _word(term: str, text: str, start_only: bool = False) -> bool:
    pattern = r"(?<![a-z0-9])" + re.escape(term.strip().lower()) + ("" if start_only else r"(?![a-z0-9])")
    return re.search(pattern, (text or "").lower()) is not None


def _get(row, key):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def reject_reason(row, f: dict) -> str | None:
    """Why the filters leave this job out (a short phrase), or None when it passes."""
    company, title, place = str(_get(row, "company") or ""), str(_get(row, "title") or ""), str(_get(row, "location") or "")
    if f.get("companies_only") and not any(_word(t, company) for t in f["companies_only"]):
        return "company is not on the only-these list"
    if any(_word(t, company) for t in f.get("companies_never") or []):
        return "company is on the never list"
    if f.get("title_words") and not any(_word(t, title, True) for t in f["title_words"]):
        return "title has none of the wanted words"
    if any(_word(t, title, True) for t in f.get("title_exclude") or []):
        return "title has an unwanted word"
    if f.get("locations_only") and not any(_word(t, place) for t in f["locations_only"]):
        return "place is not on the only-these list"
    if any(_word(t, place) for t in f.get("locations_exclude") or []):
        return "place is on the never list"
    if f.get("min_score") is not None:
        score = _get(row, "score")
        if score is None or score < f["min_score"]:
            return "score is below the run's minimum"
    if f.get("remote_only"):
        import workmode
        if "remote" not in workmode.detect(title, place, str(_get(row, "description") or "")):
            return "not a remote job"
    return None


def filter_rows(rows, f: dict):
    """(the rows that pass, a Counter of why the others were left out)."""
    kept, why = [], Counter()
    for r in rows:
        reason = reject_reason(r, f)
        if reason is None:
            kept.append(r)
        else:
            why[reason] += 1
    return kept, why


def cap_per_company(jobs, n: int):
    """At most n jobs for any one company, keeping the first (best-ranked) ones. n of 0 means no cap."""
    if not n:
        return list(jobs)
    seen, out = Counter(), []
    for j in jobs:
        key = str(_get(j, "company") or "").strip().lower()
        if seen[key] < n:
            seen[key] += 1
            out.append(j)
    return out


def from_args(args, user_id=None) -> dict:
    """The filters for a command-line run: any of --company, --not-company, --title, --not-title, --location, --not-location, --remote-only
    or --min-score given on the command line are used as they are; with --saved-filters (the button does this) the profile's saved ones are used."""
    flags = {"companies_only": "company", "companies_never": "not_company", "title_words": "title", "title_exclude": "not_title",
             "locations_only": "location", "locations_exclude": "not_location"}
    given = {k: getattr(args, a, None) for k, a in flags.items()}
    typed = any(given.values()) or getattr(args, "remote_only", False)
    if getattr(args, "saved_filters", False) and not typed and user_id is not None:
        return load(user_id)
    f = clean({**{k: v for k, v in given.items() if v}, "remote_only": bool(getattr(args, "remote_only", False))})
    f["min_score"] = None          # --min-score on the command line is already the run's cutoff (apply_agent reads it)
    return f
