"""Start and stop the apply agent, and run the email check for rejections, from buttons in the app, on the computer that runs the app.

The button runs `python main.py apply --autopilot` as a separate program, as a person would in a terminal, so it uses the same Chrome, the same
applicant.yaml and the same control panel. It only works for a page opened on this computer itself (never from another address), because the
agent drives this computer's Chrome and sends applications with the applicant's data. `apply.web_button: false` in config.yaml turns it off.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from errors import UserError

ROOT = Path(__file__).parent
LOG = ROOT / "apply_web.log"
EMAIL_LOG = ROOT / "emails_web.log"
STOP_FILE = ROOT / "apply.stop"            # the same file `python main.py apply-stop` makes; see apply_agent.STOP_FILE
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}
MAX_LIMIT = 200
DEFAULT_LIMIT = 10

_lock = threading.Lock()
_proc = None
_info: dict = {}
_eproc = None
_einfo: dict = {}


def allowed(client_host: str, host_header: str, trust_proxy: bool = False, enabled: bool = True) -> bool:
    """True only for a request that came from this computer, straight to this computer's own address, with the button not turned off."""
    if not enabled or trust_proxy:
        return False
    host = (host_header or "").lower()
    host = host[1:host.index("]")] if host.startswith("[") and "]" in host else host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return (client_host or "").lower() in LOCAL_HOSTS and host in LOCAL_HOSTS


def command(limit: int | None, autopilot: bool = True, saved_filters: bool = False) -> list[str]:
    """The program to run. The account (and search profile) is chosen with JOBFINDER_USER, not here."""
    out = [sys.executable, "main.py", "apply"]
    if autopilot:
        out.append("--autopilot")
    if limit:
        out += ["--limit", str(int(limit))]
    if saved_filters:
        out.append("--saved-filters")      # the company, title and place filters saved on the Agent tab
    return out


def clean_limit(value) -> int:
    try:
        n = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_LIMIT
    return max(1, min(MAX_LIMIT, n))


def _tail(path: Path, lines: int = 25) -> list[str]:
    try:
        text = path.read_bytes()[-20000:].decode("utf-8", errors="replace")
    except OSError:
        return []
    return [ln.rstrip() for ln in text.splitlines() if ln.strip()][-lines:]


def status() -> dict:
    """Is the agent that this page started still running, and the end of its log."""
    with _lock:
        running = _proc is not None and _proc.poll() is None
        code = None if _proc is None or running else _proc.poll()
        return {"running": running, "started": _info.get("started"), "limit": _info.get("limit"), "autopilot": _info.get("autopilot"),
                "exit_code": code, "log": _tail(LOG)}


def start(user_id: int, limit=None, autopilot: bool = True, popen=subprocess.Popen) -> dict:
    """Run the agent for this account (or search profile) with the filters saved for it. Refuses when one is already running.
    With no limit given, the one saved with the filters is used."""
    global _proc, _info
    if limit is None:
        import agentfilters
        limit = agentfilters.load(user_id).get("limit")
    limit = clean_limit(limit)
    with _lock:
        if _proc is not None and _proc.poll() is None:
            raise UserError("The agent is already running. Stop it first, or let it finish.", "busy")
        STOP_FILE.unlink(missing_ok=True)       # a stop left over from an earlier run would end this one at once
        env = {**os.environ, "JOBFINDER_USER": str(int(user_id)), "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
        log = open(LOG, "wb")
        try:
            _proc = popen(command(limit, autopilot, saved_filters=True), cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        finally:
            log.close()          # the child keeps its own copy of the handle
        _info = {"started": time.strftime("%Y-%m-%d %H:%M:%S"), "limit": limit, "autopilot": bool(autopilot)}
    return status()


def recent(state_file: Path | None = None, today: str | None = None, n: int = 15) -> dict:
    """What the agent has done: today's count for each outcome and its latest n jobs, from apply_state.json (the same record `apply` keeps)."""
    import json
    try:
        state = json.loads((state_file or ROOT / "apply_state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"today": {}, "items": []}
    today = today or time.strftime("%Y-%m-%d")
    entries = [e for e in state.values() if isinstance(e, dict) and e.get("outcome")]
    counts: dict = {}
    for e in entries:
        if str(e.get("at") or "").startswith(today):
            counts[e["outcome"]] = counts.get(e["outcome"], 0) + 1
    entries.sort(key=lambda e: str(e.get("at") or ""), reverse=True)
    items = [{"company": str(e.get("company") or ""), "title": str(e.get("title") or ""), "outcome": e["outcome"], "at": str(e.get("at") or ""),
              "note": str(e.get("note") or "")[:200], "url": str(e.get("url") or "") if str(e.get("url") or "").startswith("http") else ""} for e in entries[:n]]
    return {"today": counts, "items": items}


def email_command(dry_run: bool = False, days=None) -> list[str]:
    """`python main.py emails`: read the Gmail inbox (read-only) and mark the tracker's jobs that rejected you."""
    out = [sys.executable, "main.py", "emails"]
    if dry_run:
        out.append("--dry-run")
    if days:
        out += ["--days", str(max(1, min(365, int(days))))]
    return out


def email_status() -> dict:
    with _lock:
        running = _eproc is not None and _eproc.poll() is None
        code = None if _eproc is None or running else _eproc.poll()
        return {"running": running, "started": _einfo.get("started"), "dry_run": _einfo.get("dry_run"), "exit_code": code, "log": _tail(EMAIL_LOG)}


def email_start(user_id: int, dry_run: bool = False, days=None, popen=subprocess.Popen) -> dict:
    """Check the mail for this account's tracker. Refuses when a check is already running."""
    global _eproc, _einfo
    with _lock:
        if _eproc is not None and _eproc.poll() is None:
            raise UserError("The email check is already running.", "busy")
        env = {**os.environ, "JOBFINDER_USER": str(int(user_id)), "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
        log = open(EMAIL_LOG, "wb")
        try:
            _eproc = popen(email_command(dry_run, days), cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        finally:
            log.close()
        _einfo = {"started": time.strftime("%Y-%m-%d %H:%M:%S"), "dry_run": bool(dry_run)}
    return email_status()


def stop() -> dict:
    """Ask the agent to stop after the job it is on, the same way `python main.py apply-stop` does (it works for an agent started in a terminal too)."""
    STOP_FILE.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    return status()
