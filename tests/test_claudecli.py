"""Claude through a Claude plan (claudecli.py, `claude_backend: plan`): a request reaches Claude Code exactly as the API would have got it, the
answer comes back in the Anthropic package's shape, every way a run can fail is told in words with a code the callers know, and the setting
chooses between the two. A stand-in program (tests/fake_claude.py) plays Claude Code, so nothing here starts the real one or uses a plan."""
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import claudecli
import main
import pipeline
import rescore
import scorer
import tailor
from errors import UserError, explain

FAKE = [sys.executable, str(Path(__file__).with_name("fake_claude.py"))]
MODEL = "claude-haiku-5-5"
SYSTEM = 'Return ONLY JSON: {"verdict": "apply" | "maybe" | "skip"}\n- 100% of "quotes", bars | and\ttabs must arrive & nothing else.'
PROMPT = "CANDIDATE PROFILE\n{\"name\": \"Zoë\"}\n\nJOB POSTING\nTitle: Engineer — naïve café ✓\n%PATH% $HOME `x` 'y' \"z\" <a> & | ^ !\n"
JOB = {"company": "Acme", "title": "Software Engineer I", "location": "Austin, TX", "pay_min": None, "pay_max": None, "pay_unit": "year",
       "posted": "2026-12-01", "description": "Build services in Python."}


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name)
        self.log = self.tmp / "calls.jsonl"
        for p in (mock.patch.object(claudecli.tempfile, "gettempdir", return_value=str(self.tmp)),      # its working folder, inside this test's own
                  mock.patch.dict(os.environ, {"FAKE_CLAUDE_LOG": str(self.log), "FAKE_CLAUDE_MODE": "ok", "ANTHROPIC_API_KEY": "sk-test-not-real",
                                               "ANTHROPIC_AUTH_TOKEN": "t", "CLAUDE_CODE_SIMPLE": "1", "CLAUDE_CODE_EFFORT_LEVEL": "max"})):
            p.start()
            self.addCleanup(p.stop)

    def client(self, mode="ok", **kw):
        os.environ["FAKE_CLAUDE_MODE"] = mode
        return claudecli.Client(command=FAKE, **kw)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()] if self.log.exists() else []

    def ask(self, client, **kw):
        return client.messages.create(**{"model": MODEL, "system": SYSTEM, "max_tokens": 4096, "messages": [{"role": "user", "content": PROMPT}], **kw})

    def code(self, mode, **kw):
        with self.assertRaises(UserError) as caught:
            self.ask(self.client(mode, **kw))
        return caught.exception


class RequestTests(Base):
    def test_the_system_prompt_and_the_message_arrive_unchanged(self):
        self.ask(self.client(), output_config={"effort": "low"})
        (call,) = self.calls()
        self.assertEqual(call["stdin"], PROMPT)          # quotes, bars, percent signs, accents: all of it, on standard input
        self.assertEqual(call["system"], SYSTEM)         # the project's system prompt replaces Claude Code's own
        args = call["args"]
        self.assertEqual(args[0], "-p")
        for name, value in (("--output-format", "json"), ("--model", MODEL), ("--tools", ""), ("--max-turns", "1"), ("--effort", "low")):
            self.assertEqual(args[args.index(name) + 1], value, name)
        for switch in ("--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"):
            self.assertIn(switch, args)
        self.assertNotIn("--bare", args)                 # bare mode never reads the plan sign-in
        self.assertNotIn(PROMPT, args)

    def test_it_cannot_bill_an_api_key_and_runs_in_a_folder_of_its_own(self):
        self.ask(self.client(), output_config={"effort": "low"})
        (call,) = self.calls()
        env = call["env"]
        self.assertIsNone(env["ANTHROPIC_API_KEY"])      # set in this process (setUp), hidden from Claude Code
        self.assertIsNone(env["ANTHROPIC_AUTH_TOKEN"])
        self.assertIsNone(env["CLAUDE_CODE_SIMPLE"])
        self.assertEqual((env["DISABLE_PROMPT_CACHING"], env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"], env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"]), ("1", "1", "1"))
        self.assertEqual(env["CLAUDE_CODE_EFFORT_LEVEL"], "low")      # the request's effort, not the "max" left in the shell
        self.assertEqual(Path(call["cwd"]).resolve(), claudecli.workdir().resolve())
        self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "sk-test-not-real")      # and this process keeps its own

    def test_no_effort_is_sent_unless_the_request_asks_for_one(self):
        self.ask(self.client())
        self.assertNotIn("--effort", self.calls()[0]["args"])

    def test_one_system_prompt_file_serves_every_call(self):
        client = self.client()
        self.ask(client)
        self.ask(client)
        self.ask(client, system="Another prompt.")
        files = [a["args"][a["args"].index("--system-prompt-file") + 1] for a in self.calls()]
        self.assertEqual(files[0], files[1])
        self.assertNotEqual(files[0], files[2])

    def test_scoring_sends_what_the_api_would_have_read(self):
        """scorer.score_job with the profile marked for caching (as `rescore` sends it): the two blocks arrive joined, the mark dropped."""
        profile = {"skills": ["Python"], "do_not_assume": ["Go"]}
        res = scorer.score_job(self.client(), MODEL, profile, JOB, 80000, "RESUME TEXT", "5m")
        (call,) = self.calls()
        self.assertEqual(call["stdin"], scorer.request_text(scorer.build_request(MODEL, profile, JOB, 80000, "RESUME TEXT")))
        self.assertEqual(call["system"], scorer.SYSTEM)
        self.assertEqual(call["args"][call["args"].index("--effort") + 1], "low")
        self.assertEqual((res["fit_score"], res["verdict"], res["_in"], res["_out"], res["_model"]), (81, "apply", 1200, 300, MODEL))

    def test_only_what_it_can_do_is_accepted(self):
        client = self.client()
        two = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
        for attempt in (lambda: self.ask(client, tools=[{"type": "web_search_20250305", "name": "web_search"}]),
                        lambda: self.ask(client, messages=two),
                        lambda: self.ask(client, messages=[{"role": "user", "content": [{"type": "image", "source": {}}]}]),
                        lambda: client.messages.stream(model=MODEL, messages=[]),
                        lambda: client.messages.batches.create(requests=[]),
                        lambda: client.messages.batches.retrieve("b1")):
            with self.assertRaises(UserError) as caught:
                attempt()
            self.assertEqual(caught.exception.code, "plan_unsupported")
        self.assertEqual(self.calls(), [])               # refused before anything was started


class AnswerTests(Base):
    def test_the_answer_has_the_shape_the_anthropic_package_gives(self):
        msg = self.ask(self.client())
        self.assertEqual([b.type for b in msg.content], ["text"])
        self.assertIn("naïve café ✓", msg.content[0].text)
        self.assertEqual(scorer.reply_text(msg), msg.content[0].text)
        self.assertEqual(msg.stop_reason, "end_turn")
        self.assertEqual((msg.usage.input_tokens, msg.usage.output_tokens, msg.usage.cache_read_input_tokens, msg.usage.cache_creation_input_tokens),
                         (1200, 300, 0, 0))
        data = scorer.parse_reply(msg, MODEL)
        self.assertEqual((data["fit_score"], data["_in"], data["_out"]), (81, 1200, 300))

    def test_a_cut_off_answer_says_so(self):
        self.assertEqual(self.ask(self.client("cutoff")).stop_reason, "max_tokens")      # tailor.ask turns this into words for the person

    def test_events_and_stray_lines_around_the_result_are_tolerated(self):
        self.assertEqual(self.ask(self.client("verbose")).content[0].text, '{"ok": true}')


class FailureTests(Base):
    def test_each_failure_has_words_and_a_code(self):
        expected = {"signed_out": "plan_login", "limit": "plan_limit", "weekly": "plan_limit", "model": "plan_model", "busy": "claude_down",
                    "ratelimit": "rate_limited", "odd": "claude_error", "maxturns": "claude_error", "badflag": "cli_failed", "garbage": "cli_failed"}
        for mode, code in expected.items():
            ex = self.code(mode)
            self.assertEqual(ex.code, code, mode)
            self.assertEqual(explain(ex), (ex.message, code))        # shown to the person as written
        self.assertIn("claude auth login", self.code("signed_out").message)
        self.assertIn("resets 9pm", self.code("limit").message)       # Claude Code's own words about when
        self.assertIn("unknown option", self.code("badflag").message)

    def test_the_ones_that_would_repeat_stop_a_run(self):
        self.assertLessEqual(set(claudecli.FATAL), pipeline.FATAL)
        self.assertEqual(tuple(main.PLAN_FATAL), claudecli.FATAL)
        for code in ("plan_login", "plan_limit", "plan_model", "cli_failed", "no_cli"):
            self.assertIn(code, pipeline.FATAL)
        for code in ("rate_limited", "claude_down", "claude_error", "timeout"):      # the next job may well work
            self.assertNotIn(code, pipeline.FATAL)

    def test_an_answer_that_takes_too_long_is_stopped(self):
        self.assertEqual(self.code("hang", timeout=0.5).code, "timeout")

    def test_a_missing_program_is_explained(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.tmp), "APPDATA": str(self.tmp)}), mock.patch.object(claudecli.Path, "home", return_value=self.tmp):
            with self.assertRaises(UserError) as caught:
                claudecli.Client(command="no-such-claude-program")
        self.assertEqual(caught.exception.code, "no_cli")
        self.assertIn("claude_backend", caught.exception.message)
        gone = claudecli.Client(command=[str(self.tmp / "gone" / "claude")])
        with self.assertRaises(UserError) as caught:
            self.ask(gone)
        self.assertEqual(caught.exception.code, "no_cli")

    def test_only_so_many_run_at_once(self):
        client = self.client("slow", parallel=1)
        threads = [threading.Thread(target=self.ask, args=(client,)) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        spans = sorted((c["start"], c["end"]) for c in self.calls())
        self.assertEqual(len(spans), 3)
        for (_, ended), (began, _) in zip(spans, spans[1:]):
            self.assertLessEqual(ended, began)             # one after another, though three threads asked together


class SignInTests(Base):
    def test_status_reports_a_plan_sign_in(self):
        info = self.client().status()
        self.assertEqual((info["authMethod"], info["subscriptionType"]), ("claude.ai", "max"))
        self.assertEqual(self.calls()[0]["args"], ["auth", "status"])
        self.assertIsNone(self.calls()[0]["env"]["ANTHROPIC_API_KEY"])

    def test_signed_out_or_signed_in_with_a_key_is_refused(self):
        for mode in ("signed_out", "key"):
            with self.assertRaises(UserError) as caught:
                self.client(mode).status()
            self.assertEqual(caught.exception.code, "plan_login", mode)


class SettingTests(Base):
    def configured(self, **cfg):
        return mock.patch.object(tailor, "config_value", lambda key, default=None: cfg.get(key, default))

    def test_the_setting_chooses_and_the_environment_overrides_it(self):
        with mock.patch.dict(os.environ):
            del os.environ["CLAUDE_BACKEND"]               # tests/__init__.py sets it for every other test
            with self.configured():
                self.assertEqual(tailor.backend(), "api")              # nothing set: as before
            for word in ("plan", "Max", " subscription "):
                with self.configured(claude_backend=word):
                    self.assertEqual(tailor.backend(), "plan", word)
            with self.configured(claude_backend="api"):
                self.assertEqual(tailor.backend(), "api")
            with self.configured(claude_backend="plna"), self.assertLogs("job-finder", "WARNING"):      # a typo is not a silent switch
                self.assertEqual(tailor.backend(), "api")
            with self.configured(claude_backend="plan"), mock.patch.dict(os.environ, {"CLAUDE_BACKEND": "api"}):
                self.assertEqual(tailor.backend(), "api")
            with self.configured(claude_backend="api"), mock.patch.dict(os.environ, {"CLAUDE_BACKEND": "plan"}):
                self.assertEqual(tailor.backend(), "plan")

    def test_make_client_gives_the_stand_in_on_plan(self):
        with mock.patch.dict(os.environ, {"CLAUDE_BACKEND": "plan"}), mock.patch.object(main, "load_env"), \
                self.configured(claude_cli={"command": FAKE, "parallel": 2, "timeout_seconds": 30}):
            client = tailor.make_client()
            self.assertIsInstance(client, claudecli.Client)
            self.assertTrue(client.on_plan)
            self.assertEqual((client.command, client.timeout), (FAKE, 30.0))
            self.assertIn("fit_score", self.ask(client).content[0].text)

    def test_interview_prep_keeps_the_key_and_says_so_without_one(self):
        with mock.patch.dict(os.environ, {"CLAUDE_BACKEND": "plan"}), mock.patch.object(main, "load_env"), self.configured():
            del os.environ["ANTHROPIC_API_KEY"]
            with self.assertRaises(UserError) as caught:
                tailor.make_client(api_only=True)
            self.assertEqual(caught.exception.code, "no_api_key")
            self.assertIn("Claude plan", caught.exception.message)

    def test_without_the_setting_a_missing_key_reads_as_before(self):
        with mock.patch.object(main, "load_env"), self.configured():      # CLAUDE_BACKEND is "api" here
            del os.environ["ANTHROPIC_API_KEY"]
            with self.assertRaises(UserError) as caught:
                tailor.make_client()
            self.assertEqual(caught.exception.code, "no_api_key")
            self.assertIn("No Anthropic API key found", caught.exception.message)


class CommandTests(Base):
    def check(self, mode="ok", backend="plan", no_call=False):
        os.environ["FAKE_CLAUDE_MODE"] = mode
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"CLAUDE_BACKEND": backend}), mock.patch.object(main, "load_env"), redirect_stdout(out), \
                mock.patch.object(tailor, "config_value", lambda key, default=None: {"claude_cli": {"command": FAKE}}.get(key, default)):
            code = main.cmd_claude_check(SimpleNamespace(no_call=no_call))
        return code, out.getvalue()

    def test_claude_check_proves_the_plan_works(self):
        code, said = self.check()
        self.assertEqual(code, 0)
        self.assertIn("claude.ai, max plan", said)
        self.assertIn("Working", said)
        self.assertEqual([c["args"][0] for c in self.calls()], ["auth", "-p"])      # the sign-in, then one request

    def test_claude_check_can_skip_the_request_and_reports_a_sign_out(self):
        code, said = self.check(no_call=True)
        self.assertEqual((code, len(self.calls())), (0, 1))
        code, said = self.check("signed_out")
        self.assertEqual(code, 1)
        self.assertIn("claude auth login", said)

    def test_claude_check_on_the_api_setting_starts_nothing(self):
        code, said = self.check(backend="api")
        self.assertEqual(code, 0)
        self.assertIn("claude_backend: api", said)
        self.assertEqual(self.calls(), [])

    def test_rescore_refuses_the_batch_api_on_plan(self):
        said = []
        with mock.patch.object(rescore, "find_user", return_value={"id": 1, "email": "a@example.com"}), \
                mock.patch.object(rescore.pipeline, "_connect", return_value=mock.MagicMock()), \
                mock.patch.object(rescore.userdata, "load_settings", return_value={"min_pay": 0}), \
                mock.patch.object(rescore.userdata, "load_profile", return_value={"skills": []}), \
                mock.patch.object(rescore.limits, "paused", return_value=False):
            code = rescore.run(1, batch=True, client=self.client(), log=said.append)
        self.assertEqual(code, 1)
        self.assertIn("--batch", said[-1])
        self.assertIn("claude_backend: plan", said[-1])
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
