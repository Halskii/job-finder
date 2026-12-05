"""A stand-in for the `claude` program, for tests/test_claudecli.py. It writes down how it was called (FAKE_CLAUDE_LOG) and answers the
way FAKE_CLAUDE_MODE says, in the shapes Claude Code 2.1 prints for `claude -p --output-format json` and `claude auth status`."""
import json
import os
import sys
import time

args = sys.argv[1:]
mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
text = "" if args[:1] == ["auth"] else sys.stdin.buffer.read().decode("utf-8")


def flag(name):
    return args[args.index(name) + 1] if name in args else None


system = flag("--system-prompt-file")
record = {"args": args, "stdin": text, "cwd": os.getcwd(), "system": open(system, encoding="utf-8").read() if system else None,
          "env": {k: os.environ.get(k) for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_SIMPLE", "DISABLE_PROMPT_CACHING",
                                                 "CLAUDE_CODE_DISABLE_CLAUDE_MDS", "CLAUDE_CODE_DISABLE_AUTO_MEMORY", "CLAUDE_CODE_EFFORT_LEVEL")},
          "start": time.time()}


def finish(out="", err="", code=0):
    record["end"] = time.time()
    if os.environ.get("FAKE_CLAUDE_LOG"):
        with open(os.environ["FAKE_CLAUDE_LOG"], "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    sys.stdout.buffer.write(out.encode("utf-8"))
    sys.stderr.write(err)
    sys.exit(code)


def result(answer, is_error=False, status=None, stop="end_turn", usage=(1200, 300, 0, 0), subtype="success"):
    return json.dumps({"type": "result", "subtype": subtype, "is_error": is_error, "api_error_status": status, "result": answer, "stop_reason": stop,
                       "num_turns": 1, "session_id": "s", "total_cost_usd": 0.001,
                       "usage": {"input_tokens": usage[0], "output_tokens": usage[1], "cache_read_input_tokens": usage[2],
                                 "cache_creation_input_tokens": usage[3], "service_tier": "standard"}}) + "\n"


if args[:2] == ["auth", "status"]:
    answers = {"signed_out": {"loggedIn": False, "authMethod": "none"}, "key": {"loggedIn": True, "authMethod": "api_key"}}
    finish(json.dumps(answers.get(mode, {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"})), code=1 if mode == "signed_out" else 0)
if mode == "ok":
    finish(result('Here you go: {"fit_score": 81, "verdict": "apply", "reason": "fits — naïve café ✓"}'))
if mode == "slow":
    time.sleep(0.4)
    finish(result("{}"))
if mode == "hang":
    time.sleep(30)
if mode == "signed_out":      # what 2.1.337 prints: exit code 0, is_error true, subtype still "success"
    finish(result("Authentication error · Not logged in · Please run /login", is_error=True, stop="stop_sequence", usage=(0, 0, 0, 0)))
if mode == "limit":
    finish(result("You've hit your session limit · resets 9pm (America/Chicago)", is_error=True, status=429, usage=(0, 0, 0, 0)))
if mode == "weekly":
    finish(result("Claude usage limit reached. Your limit will reset at 3pm.", is_error=True, usage=(0, 0, 0, 0)))
if mode == "busy":
    finish(result("API Error: 529 Overloaded", is_error=True, status=529, usage=(0, 0, 0, 0)))
if mode == "ratelimit":
    finish(result("API Error: Rate limit exceeded, retry shortly", is_error=True, status=429, usage=(0, 0, 0, 0)))
if mode == "model":
    finish(result("There's an issue with the selected model (nope-9). It may not exist or you may not have access to it.", is_error=True, status=404))
if mode == "odd":
    finish(result("Something unexpected", is_error=True))
if mode == "maxturns":
    finish(result(None, subtype="error_max_turns"))
if mode == "cutoff":
    finish(result('{"fit_score": 8', stop="max_tokens"))
if mode == "badflag":
    finish(err="error: unknown option '--max-turns'\n", code=1)
if mode == "garbage":
    finish("Segmentation fault, sort of\n", code=0)
if mode == "verbose":      # a list of events, as --verbose prints, with a warning line before it
    finish("warning: something\n" + json.dumps([{"type": "system", "subtype": "init"}, json.loads(result('{"ok": true}'))]) + "\n")
finish(err=f"fake_claude: unknown mode {mode}\n", code=2)
