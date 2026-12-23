"""Claude through your Claude plan (Pro, Max, Ultra) instead of an API key.

Each request is one run of the Claude Code command-line program (`claude -p`), which is signed in with your plan. So a request counts
against the plan's usage limits (the same five-hour and weekly limits your chats and Claude Code use) and nothing is billed per token.

`Client()` stands in for `anthropic.Anthropic()` for the call this project makes almost everywhere, `client.messages.create(...)`: the
same arguments go in, and an object with the same `.content`, `.usage` and `.stop_reason` comes out, so scorer.py, tailor.py and the rest
cannot tell which of the two they were given. `claude_backend: plan` in config.yaml chooses it (see `tailor.make_client`).

What the model reads is the same as through the API: the `system` text replaces Claude Code's own system prompt and the user message is
sent as it is. The run has every tool switched off, loads no CLAUDE.md, memory, skills or MCP servers, keeps no session, and starts in an
empty folder of its own, so nothing from a project on this computer leaks into a score.

What is different from the API:
- There is no Batch API here (`rescore --batch`) and no streamed answer with web search (interview prep). Both say so in plain words.
- `max_tokens` is not passed on: Claude Code chooses the room for an answer itself. A cut-off answer is still reported (`stop_reason`).
- A `cache_control` mark on part of a message is dropped. Claude Code decides about prompt caching on its own, and for these runs of one
  question each it is switched off: every posting is different, so a cache would be written (at a higher price) and never read.
- Claude Code retries a busy or rate-limited request itself, so this module does not retry.
- Only one user message of plain text is supported, which is all the callers send.

For a copy only you use. Anthropic asks that a product serving other people sign in with an API key, so a deployed site stays on `api`."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from errors import UserError

DEFAULTS = {"command": "claude", "parallel": 4, "timeout_seconds": 600}
# failures every further call would repeat: a run of many calls stops at the first one (pipeline.FATAL includes these)
FATAL = ("no_cli", "cli_failed", "plan_login", "plan_limit", "plan_model")
INSTALL = "https://code.claude.com/docs/en/setup"

# Removed from what the `claude` process sees. With either of the first two set, Claude Code bills that key and not the plan;
# the third is its "bare" mode, which never reads the plan sign-in.
DROPPED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_SIMPLE")
FIXED_ENV = {"DISABLE_PROMPT_CACHING": "1", "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # Windows: no console window flashing up for each call made by the web app

NOT_SIGNED_IN = ("Claude Code is not signed in with your Claude plan. Open a terminal, run `claude auth login`, sign in with the account "
                 "that has the plan, then try again.")
LOGIN = re.compile(r"authentication|not (?:signed|logged) in|isn['’]t signed in|/login|invalid api key|oauth|unauthorized|token (?:has )?expired")
LIMIT = re.compile(r"usage limit|(?:session|weekly|5-hour|five-hour|plan) limit|hit your (?:[\w-]+ ){0,3}limit|out of (?:extra )?usage|limit will reset"
                   r"|limit\W{0,3}resets")
MODEL = re.compile(r"model.{0,60}(?:not found|does not exist|not available|no access|not supported)|(?:invalid|unknown) model")


def _clip(text: str, limit: int = 240) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def find_command(configured=None) -> list[str]:
    """The command that starts Claude Code, as a list for subprocess: the one configured (`claude_cli: command:` in config.yaml, or CLAUDE_CLI
    in the environment), else `claude` from PATH, else the places its installers put it. Raises a UserError when there is none."""
    given = configured or os.environ.get("CLAUDE_CLI") or DEFAULTS["command"]
    if isinstance(given, (list, tuple)):
        return [str(part) for part in given]
    found = shutil.which(str(given))
    if not found:
        home = Path.home()
        places = ([home / ".local" / "bin" / "claude.exe", Path(os.environ.get("APPDATA", "")) / "npm" / "claude.cmd"] if os.name == "nt"
                  else [home / ".local" / "bin" / "claude", home / ".claude" / "local" / "claude"])
        found = next((str(p) for p in places if p.is_file()), None)
    if not found:
        raise UserError(f"Claude Code was not found on this computer (looked for `{given}`). config.yaml says `claude_backend: plan`, which runs Claude "
                        f"through it. Install it ({INSTALL}), run `claude auth login`, and try again. Or set `claude_backend: api` to use an API key.", "no_cli")
    return [found]


def child_env(effort: str | None = None) -> dict:
    """The environment for the `claude` process: this one's, without anything that would make it bill an API key, and with the switches
    that keep a run to exactly the question asked."""
    env = {k: v for k, v in os.environ.items() if k not in DROPPED_ENV}
    env.update(FIXED_ENV)
    if effort:
        env["CLAUDE_CODE_EFFORT_LEVEL"] = effort      # this variable wins over --effort, so one left in the shell must not decide
    return env


def workdir() -> Path:
    """An empty folder of this program's own to run Claude Code in, so no project's settings, hooks or CLAUDE.md are picked up."""
    folder = Path(tempfile.gettempdir()) / "job-finder-claude"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def system_file(text: str) -> Path:
    """A file holding this system prompt. It goes to Claude Code as a file because a command line cannot safely carry long text with quotes,
    bars and line breaks (on Windows least of all). One file per distinct prompt, written once and reused by every call."""
    path = workdir() / f"system-{hashlib.sha256(text.encode('utf-8')).hexdigest()[:20]}.txt"
    if not path.exists():
        fresh = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        fresh.write_bytes(text.encode("utf-8"))      # bytes, so no line ending is rewritten on Windows
        try:
            os.replace(fresh, path)       # whole or not at all: another thread never reads half a prompt
        except PermissionError:           # Windows: another thread put the same prompt there first and it is being read
            fresh.unlink(missing_ok=True)
            if not path.exists():
                raise
    return path


def _text(content) -> str:
    """A message's (or system prompt's) content as one string: a string as it is, a list of text blocks joined (any cache mark is dropped)."""
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        kind = block.get("type", "text") if isinstance(block, dict) else getattr(block, "type", "text")
        if kind != "text":
            raise UserError("This request sends something other than text, which cannot run on the Claude plan sign-in.", "plan_unsupported")
        parts.append(block["text"] if isinstance(block, dict) else block.text)
    return "".join(parts)


def _prompt(messages) -> str:
    if not messages or len(messages) != 1 or messages[0].get("role") != "user":
        raise UserError("This request is a conversation of several messages, which cannot run on the Claude plan sign-in.", "plan_unsupported")
    return _text(messages[0]["content"])


def _result(stdout: str) -> dict | None:
    """The result object in what `claude -p --output-format json` printed, or None when there is none. Normally the output is that one
    object; a list of events (what --verbose prints) and stray lines around it are tolerated."""
    text = (stdout or "").strip()
    candidates = [text] + [line for line in reversed(text.splitlines()) if line.lstrip().startswith(("{", "["))]
    for piece in candidates:
        try:
            data = json.loads(piece)
        except ValueError:
            continue
        if isinstance(data, list):
            data = next((item for item in reversed(data) if isinstance(item, dict) and item.get("type") == "result"), None)
        if isinstance(data, dict) and ("result" in data or "is_error" in data or data.get("type") == "result"):
            return data
    return None


def problem(data: dict, model: str = "") -> UserError:
    """The error for a run Claude Code reported as failed, in words for the person, with a code the callers know how to treat."""
    said = _clip(data.get("result") or data.get("subtype") or "no details given")
    low, status = said.lower(), data.get("api_error_status")
    if "credit balance" in low:
        return UserError("Claude Code is billing an account that is out of credit, not your plan. Run `claude auth status` to see how it is signed in.", "no_credit")
    if LIMIT.search(low):
        return UserError(f"Your Claude plan's usage limit is reached, so nothing more can run until it resets. Claude Code said: {said}", "plan_limit")
    if status == 401 or LOGIN.search(low):
        return UserError(f"{NOT_SIGNED_IN} (Claude Code said: {said})", "plan_login")
    if status == 404 or MODEL.search(low):
        return UserError(f"Your Claude plan could not use the model `{model}`. Claude Code said: {said}", "plan_model")
    if status == 429 or "rate limit" in low:
        return UserError("Claude is getting too many requests right now. Wait a minute and try again.", "rate_limited")
    if status in (500, 502, 503, 504, 529) or "overloaded" in low:
        return UserError("Claude is having trouble right now. Try again in a minute.", "claude_down")
    if status == 403:
        return UserError(f"Your Claude account is not allowed to do this. Claude Code said: {said}", "forbidden")
    return UserError(f"Claude Code could not answer this one. It said: {said}", "claude_error")


def stop(proc) -> None:
    """End a `claude` process that is still running, with whatever it started. On Windows the program can be a small script that starts the
    real one, and ending only the script would leave that one running and this thread waiting for it, so the whole tree is ended."""
    if proc.poll() is None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, creationflags=NO_WINDOW)
        else:
            proc.kill()
    try:
        proc.communicate(timeout=10)
    except Exception:
        pass


class _NoBatches:
    """Stands where `client.messages.batches` is, to say why it cannot be used."""

    def _refuse(self, *args, **kwargs):
        raise UserError("The Batch API needs an API key: it does not run on the Claude plan sign-in. Run this without --batch, "
                        "or with CLAUDE_BACKEND=api set for this one command.", "plan_unsupported")

    create = retrieve = results = cancel = _refuse


class Client:
    """`client.messages.create(...)` answered by Claude Code signed in with a Claude plan. `parallel` is how many `claude` processes run at
    once (the rest of the callers' worker threads wait their turn), `timeout` the seconds one answer may take."""

    on_plan = True       # callers read this to word a cost as "not billed", and to refuse what only the API can do

    def __init__(self, command=None, parallel: int | None = None, timeout: float | None = None):
        self.command = find_command(command)
        self.timeout = float(timeout or DEFAULTS["timeout_seconds"])
        self._gate = threading.BoundedSemaphore(max(1, int(parallel or DEFAULTS["parallel"])))
        self.messages = SimpleNamespace(create=self.create, stream=self._no_stream, batches=_NoBatches())

    def _no_stream(self, *args, **kwargs):
        raise UserError("A streamed answer with web search does not run on the Claude plan sign-in yet. It needs an API key.", "plan_unsupported")

    def _call(self, args: list[str], *, text: str | None = None, effort: str | None = None, timeout: float | None = None):
        """Run Claude Code with these arguments and this text on its standard input. Returns what it printed and how it ended."""
        limit = timeout or self.timeout
        try:
            proc = subprocess.Popen([*self.command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    cwd=str(workdir()), env=child_env(effort), creationflags=NO_WINDOW)
        except OSError as ex:
            raise UserError(f"Claude Code could not be started ({_clip(ex, 120)}). Check that `{self.command[0]}` runs in a terminal, "
                            f"or set `claude_cli: command:` in config.yaml to where it is.", "no_cli") from None
        try:
            # bytes both ways: in text mode Windows would rewrite every line ending of the prompt on its way in
            out, err = proc.communicate((text or "").encode("utf-8"), timeout=limit)
        except subprocess.TimeoutExpired:
            stop(proc)
            raise UserError(f"Claude took longer than {int(limit // 60) or 1} minute(s) to answer, so the request was stopped. Try again.", "timeout") from None
        except BaseException:      # Ctrl-C while waiting: do not leave the program running behind
            stop(proc)
            raise
        return SimpleNamespace(stdout=out.decode("utf-8", "replace"), stderr=err.decode("utf-8", "replace"), returncode=proc.returncode)

    def create(self, *, model: str, messages, system=None, **options):
        """One request, answered as the Anthropic package would answer it: `.content` (one text block), `.stop_reason`, `.usage`."""
        if options.get("tools"):
            raise UserError("A request that uses tools (such as web search) cannot run on the Claude plan sign-in.", "plan_unsupported")
        effort = (options.get("output_config") or {}).get("effort")
        args = ["-p", "--output-format", "json", "--model", model,
                "--system-prompt-file", str(system_file(_text(system) if system else "Answer the request.")),
                "--tools", "", "--strict-mcp-config", "--disallowedTools", "mcp__*", "--disable-slash-commands", "--no-session-persistence",
                "--max-turns", "1"]
        if effort:
            args += ["--effort", str(effort)]
        prompt = _prompt(messages)
        with self._gate:
            done = self._call(args, text=prompt, effort=effort)
        data = _result(done.stdout)
        if data is None:      # it never got as far as a request: an option this version does not know, a crash, a broken install
            said = _clip(done.stderr or done.stdout or f"it stopped with exit code {done.returncode}")
            raise UserError(f"Claude Code did not run the request. It said: {said}", "cli_failed")
        if data.get("is_error") or str(data.get("subtype") or "success") != "success":
            raise problem(data, model)
        used = data.get("usage") or {}

        def count(key: str) -> int:
            return int(used.get(key) or 0)

        usage = SimpleNamespace(input_tokens=count("input_tokens"), output_tokens=count("output_tokens"),
                                cache_read_input_tokens=count("cache_read_input_tokens"),
                                cache_creation_input_tokens=count("cache_creation_input_tokens"))
        answer = data.get("result")
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=answer if isinstance(answer, str) else "")],
                               stop_reason=data.get("stop_reason") or "end_turn", usage=usage, model=model, role="assistant")

    def status(self) -> dict:
        """How Claude Code is signed in (`claude auth status`), or a UserError when it is not, or is signed in with something that is
        billed per token. Returns what it reported, which includes `authMethod`."""
        done = self._call(["auth", "status"], timeout=60)
        try:
            info = json.loads((done.stdout or "").strip())
        except ValueError:
            info = None
        if not isinstance(info, dict):
            raise UserError(f"Claude Code did not report how it is signed in. It said: {_clip(done.stderr or done.stdout or 'nothing')}", "cli_failed")
        if not info.get("loggedIn"):
            raise UserError(NOT_SIGNED_IN, "plan_login")
        method = info.get("authMethod")
        if method not in ("claude.ai", "oauth_token"):
            raise UserError(f"Claude Code is signed in with `{method}`, not a Claude plan, so its requests would be billed per token. "
                            f"Run `claude auth login` and sign in with the account that has the plan.", "plan_login")
        return info


# ---------------------------------------------------------------- waiting for the plan limit to reset

MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
RESET_AT = re.compile(r"resets?(?:\s+at)?\s*:?\s*(?:(?:on\s+)?(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+)?([a-z]{3})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s*(?:at\s+)?)?"
                      r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m?\b", re.I)
RESET_IN = re.compile(r"(?:resets?|try again|available)\s+in\s+(?:(\d+)\s*(?:h|hr|hrs|hours?))?\s*(?:and\s+)?(?:(\d+)\s*(?:m|min|mins|minutes?))?", re.I)


def limit_reset_time(text: str, now: datetime | None = None) -> datetime | None:
    """When the plan limit resets, read from what Claude Code said, in this computer's local time; None when it does not say. It understands
    "limit reached|1765000000" (a Unix time), "resets 3pm", "will reset at 9:30 PM (America/Chicago)", "resets Dec 8, 9am" and "resets in 2 hours
    14 minutes". A time with no date means the next time the clock shows it."""
    now = now or datetime.now()
    text = str(text or "")
    stamp = re.search(r"\|\s*(\d{10})(\d{3})?\b", text)
    if stamp:
        return datetime.fromtimestamp(int(stamp.group(1)))
    at = RESET_AT.search(text)
    if at:
        month, day, hour, minute, half = at.groups()
        hour = int(hour) % 12 + (12 if half.lower() == "p" else 0)
        try:
            if month and month.lower() in MONTHS:
                when = datetime(now.year, MONTHS[month.lower()], int(day), hour, int(minute or 0))
                return when if when > now - timedelta(days=1) else when.replace(year=now.year + 1)
            when = now.replace(hour=hour, minute=int(minute or 0), second=0, microsecond=0)
            return when if when > now else when + timedelta(days=1)
        except ValueError:
            return None
    ahead = RESET_IN.search(text)
    if ahead and (ahead.group(1) or ahead.group(2)):
        return now + timedelta(hours=int(ahead.group(1) or 0), minutes=int(ahead.group(2) or 0))
    return None


def clock(when: datetime, now: datetime | None = None) -> str:
    now = now or datetime.now()
    hour = when.strftime("%I:%M %p").lstrip("0")
    return hour if when.date() == now.date() else f"{hour} on {when.strftime('%A, %b')} {when.day}"


def wait_for_limit(message: str, say, should_stop=None, buffer_minutes: float = 3, retry_minutes: float = 30) -> bool:
    """The plan's usage limit is reached (`message` is what Claude Code said): wait until it resets, then return True so the caller carries
    on. False when `should_stop()` became true during the wait. When the message gives no time, the wait is `retry_minutes`, after which
    the caller tries again and comes back here if the limit still holds. The exact words are added to apply_limit.log."""
    try:
        with open(Path(__file__).parent / "apply_limit.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M} {message}\n")
    except OSError:
        pass
    when = limit_reset_time(message)
    if when:
        when += timedelta(minutes=buffer_minutes)
        say(f"Paused: your Claude plan's usage limit is reached. Continuing by itself at {clock(when)}.")
    else:
        when = datetime.now() + timedelta(minutes=retry_minutes)
        say(f"Paused: your Claude plan's usage limit is reached, and Claude Code did not say when it resets. Trying again at {clock(when)}.")
    while datetime.now() < when:
        if should_stop and should_stop():
            return False
        time.sleep(2)
    return True
