import json
import tempfile
import unittest
from pathlib import Path

import apply_agent as A
from errors import UserError


class FakeSession:
    """Answers from a script: the first reply is the fill answer, the rest are answers to the page checks."""
    def __init__(self, replies):
        self.replies, self.sent, self.closed = list(replies), [], False

    def send(self, text):
        self.sent.append(text)

    def wait_result(self, timeout, should_stop):
        if should_stop():
            raise A.Stopped()
        item = self.replies.pop(0) if self.replies else {"state": "not_submitted", "evidence": ""}
        if isinstance(item, Exception):
            raise item
        return {"type": "result", "result": json.dumps(item)}

    def close(self):
        self.closed = True


class Keys:
    def __init__(self, *keys):
        self.keys = list(keys)

    def get(self, wait):
        return self.keys.pop(0) if self.keys else None


class Tracker:
    def __init__(self, dead=()):
        self.applied, self.flagged, self.dead, self.gone = [], [], set(dead), []

    def is_dead(self, job):
        return job["id"] in self.dead

    def mark_dead(self, job):
        self.gone.append(job["id"])

    def trash(self, job, note):
        self.trashed = getattr(self, "trashed", []) + [(job["id"], note)]

    def mark_applied(self, job, note):
        self.applied.append((job["id"], note))

    def flag(self, job, note):
        self.flagged.append((job["id"], note))


OPEN = {"status": "open", "reason": "posting is live"}
JOB = {"id": "gh:acme:1", "company": "Acme", "title": "Engineer", "location": "Austin, TX", "url": "https://x.test/1", "score": 80, "status": "new"}
READY = {"status": "ready_for_review", "reason": "last page", "filled_summary": "Filled it.", "needs_you": ["SSN"],
         "drafted_answers": [{"question": "Why us?", "answer": "Because."}]}
SETTINGS = dict(A.DEFAULTS, tailor=False, poll_seconds=0, review_timeout_minutes=1, max_applications=5)


class ApplierTests(unittest.TestCase):
    def resume(self, folder):
        path = Path(folder, "base.pdf")
        path.write_bytes(b"%PDF")
        return path

    def make(self, session, keys=(), jobs=None):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tmp = Path(self.tmp.name)
        (tmp / "stop").unlink(missing_ok=True)
        self.tracker, self.said = Tracker(), []
        self.session = session
        return A.Applier({"contact": {}}, dict(SETTINGS), self.tracker, self.said.append, Keys(*keys), lambda: session, None, None,
                         state_path=tmp / "state.json", stop_file=tmp / "stop", staging_root=tmp / "stage", resume_path=self.resume(tmp))

    def go(self, ap, jobs=None):
        return ap.run(jobs or [JOB])

    def test_the_agent_prompt_forbids_submitting_and_the_session_can_only_read_and_browse(self):
        self.assertIn("NEVER click the button that finally submits", A.SYSTEM)
        args = A.agent_args("m", "medium", 10, Path("sys.txt"))
        self.assertEqual(args[args.index("--tools") + 1], "Read")
        self.assertEqual(args[args.index("--allowedTools") + 1], "Read,mcp__claude-in-chrome")
        self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("--chrome", args)

    def test_a_confirmation_marks_the_job_applied(self):
        ap = self.make(FakeSession([OPEN, READY, {"state": "not_submitted"}, {"state": "submitted", "evidence": "Application received"}]))
        counts = self.go(ap)
        self.assertEqual(counts["applied"], 1)
        self.assertEqual(self.tracker.applied[0][0], JOB["id"])
        self.assertIn("Application received", self.tracker.applied[0][1])
        self.assertTrue(self.session.closed)
        self.assertEqual(json.loads(Path(self.tmp.name, "state.json").read_text())[JOB["id"]]["outcome"], "applied")

    def test_verification_after_submitting_is_flagged_not_applied(self):
        ap = self.make(FakeSession([OPEN, READY, {"state": "submitted_needs_verification", "evidence": "enter the code we emailed"}]))
        self.go(ap)
        self.assertEqual(self.tracker.applied, [])
        self.assertEqual(len(self.tracker.flagged), 1)

    def test_a_dead_posting_found_on_the_page_is_removed_and_the_run_moves_on(self):
        ap = self.make(FakeSession([]))
        ap.session_factory = lambda: FakeSession([{"status": "closed", "reason": "This job is no longer accepting applications"}])
        counts = self.go(ap, [JOB, dict(JOB, id="gh:acme:2", title="Next job")])
        self.assertEqual(self.tracker.gone, [JOB["id"], "gh:acme:2"])
        self.assertEqual((self.tracker.flagged, self.tracker.applied, counts["closed"]), ([], [], 2))
        self.assertEqual(ap.state[JOB["id"]]["outcome"], "closed")
        self.assertTrue(any("DEAD POSTING" in line and "moved on" in line for line in self.said))

    def test_a_posting_the_employer_site_has_taken_down_is_removed_before_anything_is_made(self):
        ap = self.make(FakeSession([]))
        self.tracker.dead.add(JOB["id"])
        sessions = [FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}])]
        ap.session_factory = lambda: sessions.pop(0)
        counts = self.go(ap, [JOB, dict(JOB, id="gh:acme:2", title="Next job")])
        self.assertEqual(self.tracker.gone, [JOB["id"]])
        self.assertEqual((counts["closed"], counts["applied"]), (1, 1))
        self.assertEqual([i for i, _ in self.tracker.applied], ["gh:acme:2"])

    def test_each_blocking_state_is_flagged_and_never_applied(self):
        for status in ("needs_verification", "needs_login", "blocked"):
            ap = self.make(FakeSession([{"status": status, "reason": "CAPTCHA"}]))
            self.go(ap)
            self.assertEqual(self.tracker.applied, [], status)
            self.assertEqual(len(self.tracker.flagged), 1, status)

    def test_an_unreadable_answer_is_blocked_not_success(self):
        ap = self.make(FakeSession([]))
        ap.session_factory = lambda: type("S", (FakeSession,), {"wait_result": lambda s, t, st: {"type": "result", "result": "all done!"}})([])
        self.go(ap)
        self.assertEqual(self.tracker.applied, [])
        self.assertEqual(len(self.tracker.flagged), 1)

    def test_keys_d_s_f(self):
        ap = self.make(FakeSession([OPEN, READY]), keys=[None, None, "d"])
        self.go(ap)
        self.assertEqual(len(self.tracker.applied), 1)
        ap = self.make(FakeSession([OPEN, READY]), keys=[None, None, "s"])
        self.go(ap)
        self.assertEqual((self.tracker.applied, self.tracker.flagged), ([], []))
        self.assertEqual(json.loads(Path(self.tmp.name, "state.json").read_text())[JOB["id"]]["outcome"], "passed")
        ap = self.make(FakeSession([OPEN, READY]), keys=[None, None, "f"])
        self.go(ap)
        self.assertEqual(len(self.tracker.flagged), 1)

    def test_s_skips_a_job_while_it_is_checked_or_filled(self):
        ap = self.make(FakeSession([OPEN, READY]), keys=[None, "s"])       # not while it is checked, then while it fills
        self.go(ap)
        self.assertEqual((self.tracker.applied, self.tracker.flagged), ([], []))
        self.assertEqual(json.loads(Path(self.tmp.name, "state.json").read_text())[JOB["id"]]["outcome"], "passed")
        self.assertTrue(self.session.closed)
        ap = self.make(FakeSession([OPEN, READY]), keys=["s"])             # while it is checked: nothing else is sent
        self.go(ap)
        self.assertEqual(len(self.session.sent), 1)
        self.assertEqual(ap.state[JOB["id"]]["outcome"], "passed")

    def test_nothing_is_made_for_a_posting_that_is_dead_or_blocked(self):
        for first, check in (({"status": "closed", "reason": "filled"}, "gone"), ({"status": "needs_verification", "reason": "CAPTCHA"}, "flagged"),
                             ({"status": "already_applied", "reason": "you applied"}, "applied")):
            ap = self.make(FakeSession([first]))
            made, rated = [], []
            ap.tailor_fn = lambda *a: made.append(a)
            ap.rating_fn = lambda j: rated.append(j) or {"found": True, "rating": 4.0}
            ap.settings["tailor"] = True
            self.go(ap)
            self.assertEqual(made, [], check)
            self.assertEqual(len(self.session.sent), 1, check)             # only the "open and check it" message, never the application

    def test_a_company_rated_below_the_minimum_is_trashed_before_anything_else_is_done(self):
        ap = self.make(FakeSession([OPEN, READY]))
        made = []
        ap.tailor_fn = lambda *a: made.append(a)
        ap.rating_fn = lambda j: {"found": True, "rating": 1.9, "reviews": "300"}
        self.go(ap)
        self.assertEqual(self.session.sent, [])                      # the browser session was never even asked to open the posting
        self.assertEqual(made, [])
        self.assertEqual([x[0] for x in self.tracker.trashed], [JOB["id"]])
        self.assertIn("1.9", self.tracker.trashed[0][1])
        self.assertEqual((self.tracker.applied, self.tracker.flagged), ([], []))
        self.assertEqual(ap.state[JOB["id"]]["outcome"], "trashed")
        self.assertEqual(ap.counts["trashed"], 1)
        self.assertTrue(any("LOW GLASSDOOR RATING" in line for line in self.said))
        self.assertIn("trashed", A.LOCKED)                           # a later run does not pick it up again

    def test_a_rating_at_the_minimum_unknown_or_with_the_rule_off_does_not_trash(self):
        for result, floor in (({"found": True, "rating": 2.0}, 2.0), ({"found": False, "why": "login wall"}, 2.0), ({"found": True, "rating": "1.5"}, 0),
                              ({"found": True, "rating": None}, 2.0), ({"found": True, "rating": 3.4}, 2.0)):
            ap = self.make(FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}]))
            ap.settings["min_glassdoor_rating"] = floor
            ap.rating_fn = lambda j, r=result: r
            self.go(ap)
            self.assertFalse(hasattr(self.tracker, "trashed"), (result, floor))
            self.assertEqual(len(self.session.sent) > 0, True)
        ap = self.make(FakeSession([OPEN, READY]))
        ap.rating_fn = lambda j: {"found": True, "rating": "1.5"}     # a rating that arrives as text still counts
        self.go(ap)
        self.assertEqual(ap.counts["trashed"], 1)

    def test_a_dead_posting_is_taken_down_and_put_in_the_trash_but_a_tracked_job_keeps_its_status(self):
        import sys
        import types
        calls = []
        fake_db = types.SimpleNamespace(set_status_exact=lambda conn, jid, status, note="": calls.append(("status", jid, status, note)))
        fake_live = types.SimpleNamespace(CLOSED="closed", record=lambda conn, results: calls.append(("closed", results)))
        saved = {k: sys.modules.get(k) for k in ("db", "liveness")}
        sys.modules.update(db=fake_db, liveness=fake_live)
        try:
            tracker = A.DbTracker(object())
            tracker.mark_dead(dict(JOB, status="new"))
            self.assertEqual(calls[0], ("closed", {JOB["id"]: "closed"}))
            self.assertEqual(calls[1][:3], ("status", JOB["id"], "skipped"))
            self.assertIn("no longer open", calls[1][3])
            calls.clear()
            tracker.mark_dead(dict(JOB, status="applied"))
            self.assertEqual([c[0] for c in calls], ["closed"])
        finally:
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

    def tailor_spy(self, ap):
        made = []

        def fn(kind, conn, job_id, folder):
            made.append(kind)
            (folder / f"{kind}.pdf").write_bytes(b"%PDF")
            return f"{kind}.pdf"
        ap.tailor_fn = fn
        ap.settings["tailor"] = True
        return made

    def test_no_cover_letter_is_made_when_the_application_has_no_place_to_upload_one(self):
        ap = self.make(FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}]))
        made = self.tailor_spy(ap)
        self.go(ap)
        self.assertEqual(made, ["resume"])
        self.assertIn("not made yet", self.session.sent[1])
        self.assertIn("No cover letter exists yet", A.SYSTEM)

    def test_the_cover_letter_is_written_when_the_agent_reaches_the_upload_then_the_application_goes_on(self):
        ask = {"status": "need_cover_letter", "reason": "Cover letter upload on page 2"}
        ap = self.make(FakeSession([OPEN, ask, READY, {"state": "submitted", "evidence": "ok"}]))
        made = self.tailor_spy(ap)
        self.go(ap)
        self.assertEqual(made, ["resume", "cover_letter"])
        self.assertIn("COVER LETTER READY", self.session.sent[2])
        self.assertIn("cover_letter.pdf", self.session.sent[2])
        self.assertEqual(len(self.tracker.applied), 1)                # the same session carried on to review and the confirmation

    def test_a_cover_letter_that_could_not_be_made_does_not_stop_the_application(self):
        ask = {"status": "need_cover_letter", "reason": "upload"}
        ap = self.make(FakeSession([OPEN, ask, READY, {"state": "submitted", "evidence": "ok"}]))
        ap.tailor_fn = lambda kind, *a: (_ for _ in ()).throw(RuntimeError("no")) if kind == "cover_letter" else (a[2] / "r.pdf").write_bytes(b"%PDF") and "r.pdf"
        ap.settings["tailor"] = True
        self.go(ap)
        self.assertIn("No cover letter could be made", self.session.sent[2])
        self.assertEqual(len(self.tracker.applied), 1)

    def test_asking_for_a_cover_letter_twice_is_a_blocked_page(self):
        ask = {"status": "need_cover_letter", "reason": "upload"}
        ap = self.make(FakeSession([OPEN, ask, ask]))
        self.tailor_spy(ap)
        self.go(ap)
        self.assertEqual(self.tracker.applied, [])
        self.assertEqual(len(self.tracker.flagged), 1)

    def test_a_failing_rating_lookup_never_stops_the_application(self):
        ap = self.make(FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}]))
        def boom(j):
            raise RuntimeError("chrome busy")
        ap.rating_fn = boom
        self.go(ap)
        self.assertEqual(len(self.tracker.applied), 1)

    def test_the_second_message_carries_the_applicant_data_after_the_files_exist(self):
        ap = self.make(FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}]))
        self.go(ap)
        self.assertIn("STEP 1 OF 2", self.session.sent[0])
        self.assertNotIn("APPLICANT DATA", self.session.sent[0])
        self.assertIn("STEP 2 OF 2", self.session.sent[1])
        self.assertIn("APPLICANT DATA", self.session.sent[1])

    def test_the_stop_file_stops_the_run_and_leaves_the_job_alone(self):
        ap = self.make(FakeSession([OPEN, READY]))
        ap.stop_file.write_text("x")
        self.go(ap)
        self.assertEqual((self.tracker.applied, self.tracker.flagged), ([], []))
        self.assertFalse(Path(self.tmp.name, "state.json").exists())

    def test_a_plan_limit_stops_everything(self):
        ap = self.make(FakeSession([UserError("limit", "plan_limit")]))
        self.go(ap, [JOB, dict(JOB, id="gh:acme:2")])
        self.assertEqual(self.tracker.flagged, [])
        self.assertEqual(len(self.said and [s for s in self.said if "Stopping" in s]), 1)

    def test_the_session_cap_is_respected(self):
        ap = self.make(FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}]))
        ap.settings["max_applications"] = 1
        sessions = [FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}]) for _ in range(2)]
        ap.session_factory = lambda: sessions.pop(0)
        counts = self.go(ap, [JOB, dict(JOB, id="gh:acme:2")])
        self.assertEqual(counts["applied"], 1)
        self.assertEqual(len(sessions), 1)


class ResumeTests(unittest.TestCase):
    def test_the_resume_is_found_in_the_resume_folder_and_the_staged_copy_is_named_for_the_candidate(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "resume").mkdir()
            (root / "resume" / "notes.pdf").write_bytes(b"x")
            (root / "resume" / "James Hall Resume.pdf.pdf").write_bytes(b"%PDF")
            old = A.ROOT
            A.ROOT = root
            try:
                self.assertEqual(A.find_resume().name, "James Hall Resume.pdf.pdf")
                (root / "resume.pdf").write_bytes(b"%PDF")
                self.assertEqual(A.find_resume().name, "resume.pdf")                # the project folder comes first
                self.assertEqual(A.find_resume({"resume_file": "resume/James Hall Resume.pdf.pdf"}).name, "James Hall Resume.pdf.pdf")
                (root / "resume.pdf").unlink()
                for f in (root / "resume").glob("*"):
                    f.unlink()
                with self.assertRaises(UserError) as cm:
                    A.find_resume()
                self.assertIn("No resume PDF found", cm.exception.message)
            finally:
                A.ROOT = old
        with tempfile.TemporaryDirectory() as d:
            base = Path(d, "x.pdf")
            base.write_bytes(b"%PDF")
            files = A.prepare_files(None, JOB, dict(SETTINGS), None, lambda *_: None, Path(d, "stage"), base, "James_Hall")
            self.assertEqual(files["resume"].name, "James_Hall_Resume.pdf")
            self.assertTrue(files["resume"].exists())


class HelperTests(unittest.TestCase):
    def test_extract_json_tolerates_fences_and_text(self):
        self.assertEqual(A.extract_json('Sure.\n```json\n{"a": {"b": "}"}}\n```'), {"a": {"b": "}"}})
        with self.assertRaises(ValueError):
            A.extract_json("no json here")

    def test_pick_jobs_skips_handled_and_avoided(self):
        rows = [dict(JOB, id="1"), dict(JOB, id="2"), dict(JOB, id="3", company="Evil Corp"), dict(JOB, id="4")]
        picked = A.pick_jobs(rows, {"1": {"outcome": "applied"}, "4": {"outcome": "flagged"}}, {"avoid": {"companies": ["evil"]}}, 10)
        self.assertEqual([r["id"] for r in picked], ["2"])

    def test_places_the_candidate_avoids_are_not_picked(self):
        places = ["California", "Florida", "New York City", "Europe (UK, Ireland etc)", "Europe"]
        ok = ["Austin, TX", "Remote", "Remote - US", "Chicago, IL", "Raleigh, NC", "Buffalo, NY", "Canton, OH", ""]
        bad = ["San Francisco, CA", "Remote - California", "Miami, FL", "Orlando, Florida", "New York, NY", "Brooklyn, NY", "NYC", "London, UK", "Dublin, Ireland",
               "Berlin, Germany", "Remote, EMEA"]
        for loc in ok:
            self.assertIsNone(A.avoided_place(loc, places), loc)
        for loc in bad:
            self.assertIsNotNone(A.avoided_place(loc, places), loc)
        rows = [dict(JOB, id="a", location="Austin, TX"), dict(JOB, id="b", location="San Jose, CA")]
        self.assertEqual([r["id"] for r in A.pick_jobs(rows, {}, {"avoid": {"locations": places}}, 5)], ["a"])

    def test_the_prompt_lets_the_browser_handle_passwords_and_answers_the_criminal_question(self):
        self.assertIn("NEVER type a password yourself", A.SYSTEM)
        self.assertIn("suggested strong password", A.SYSTEM)
        self.assertIn("answered \"No\"", A.SYSTEM)
        self.assertIn("WRITING REFERENCE", A.job_prompt(JOB, {"contact": {}}, {"resume": Path("R.pdf"), "cover_letter": None}) if A.writing_reference() else "WRITING REFERENCE")

    def test_the_applicant_file_must_be_complete(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d, "a.yaml")
            p.write_text("contact: {first_name: A}\n")
            with self.assertRaises(UserError) as cm:
                A.load_applicant(p)
            self.assertIn("contact.email", cm.exception.message)
            self.assertIn("work_authorization.authorized_us", cm.exception.message)

    def test_the_example_file_parses_and_lists_what_is_required(self):
        import yaml
        data = yaml.safe_load(Path(A.ROOT, "applicant.example.yaml").read_text(encoding="utf-8"))
        for section, key in A.REQUIRED:
            self.assertIn(key, data[section])

    def test_a_job_prompt_carries_the_job_and_files(self):
        text = A.job_prompt(JOB, {"contact": {"email": "a@b.c"}}, {"resume": Path("R.pdf"), "cover_letter": None})
        for part in ("Acme", "https://x.test/1", "a@b.c", "R.pdf", "not made yet"):
            self.assertIn(part, text)


class PanelTests(unittest.TestCase):
    def resume(self, folder):
        path = Path(folder, "base.pdf")
        path.write_bytes(b"%PDF")
        return path

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.commands = A.Commands(keyboard=False)
        self.stop = Path(self.tmp.name, "stop")
        self.panel = A.Panel(self.commands, self.stop, 10, port=0)
        self.addCleanup(self.panel.close)
        self.base = self.panel.url.split("?")[0]
        self.token = self.panel.token

    def get(self, path):
        import urllib.error
        import urllib.request
        try:
            with urllib.request.urlopen(self.base.rstrip("/") + path, timeout=5) as r:
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as ex:
            return ex.code, ""

    def post(self, body):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.base + "cmd", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as ex:
            return ex.code

    def test_the_page_and_status_need_the_token(self):
        self.assertEqual(self.get("/")[0], 403)
        self.assertEqual(self.get("/status")[0], 403)
        code, page = self.get(f"/?t={self.token}")
        self.assertEqual(code, 200)
        for label in ("I submitted it", "Skip this job", "STOP NOW"):
            self.assertIn(label, page)
        self.panel.update(phase="review", job={"title": "Eng", "company": "Acme", "url": "u"})
        self.panel.log("hello")
        code, body = self.get(f"/status?t={self.token}")
        data = json.loads(body)
        self.assertEqual((code, data["phase"], data["cap"], data["log"]), (200, "review", 10, ["hello"]))

    def test_the_page_script_keeps_its_newlines_escaped(self):
        script = A.PANEL_PAGE[A.PANEL_PAGE.index("<script>"):]
        self.assertIn("join('\\n')", script)       # a raw line break inside a JS string would break the whole page
        for line in script.splitlines():
            self.assertEqual(line.count("'") % 2 + line.count("`") % 2 * 0, 0, line) if "'" in line and "\\'" not in line and '"' not in line else None

    def test_buttons_become_the_same_commands_as_the_keys(self):
        for cmd, key in (("done", "d"), ("skip", "s"), ("flag", "f"), ("quit", "q")):
            self.assertEqual(self.post({"t": self.token, "cmd": cmd}), 200)
            self.assertEqual(self.commands.get(1), key)
        self.assertFalse(self.stop.exists())
        self.assertEqual(self.post({"t": self.token, "cmd": "stop"}), 200)
        self.assertTrue(self.stop.exists())

    def test_a_wrong_token_or_command_changes_nothing(self):
        self.assertEqual(self.post({"t": "nope", "cmd": "stop"}), 403)
        self.assertEqual(self.post({"cmd": "done"}), 403)
        self.assertEqual(self.post({"t": self.token, "cmd": "format-disk"}), 400)
        self.assertFalse(self.stop.exists())
        self.assertIsNone(self.commands.get(0.1))

    def test_the_job_card_has_the_facts_and_a_summary_that_arrives_after(self):
        job = dict(JOB, pay_min=100000, pay_max=130000, pay_unit="year", verdict="strong",
                   analysis=json.dumps({"reason": "Matches the Java and Azure work."}), description="<p>Build <b>services</b> in Java.</p>")
        info = A.job_info(job)
        self.assertEqual((info["company"], info["location"], info["reason"]), ("Acme", "Austin, TX", "Matches the Java and Azure work."))
        self.assertIn("100", info["pay"])
        self.assertEqual(A.job_info(JOB)["pay"], A.job_info(dict(JOB, pay_min=None))["pay"])      # no pay columns: shown as not disclosed, no crash
        self.assertEqual(A.fallback_summary(job), "Build services in Java.")
        got = []
        tracker = Tracker()
        ap = A.Applier({"contact": {}}, dict(SETTINGS), tracker, got.append, self.commands, lambda: FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}]),
                       None, None, state_path=Path(self.tmp.name, "s2.json"), stop_file=self.stop, staging_root=Path(self.tmp.name, "stage2"), panel=self.panel, resume_path=self.resume(Path(self.tmp.name)),
                       summary_fn=lambda j: "A backend role building Java services on Azure.")
        ap.run([job])
        shown = json.loads(self.get(f"/status?t={self.token}")[1])["job"]
        self.assertEqual(shown["summary"], "A backend role building Java services on Azure.")
        self.assertEqual(shown["pay"], info["pay"])

    def test_a_failed_summary_falls_back_to_the_posting_text(self):
        def boom(j):
            raise RuntimeError("no")
        ap = A.Applier({"contact": {}}, dict(SETTINGS), Tracker(), lambda *_: None, self.commands, None, None, None, panel=self.panel, summary_fn=boom,
                       state_path=Path(self.tmp.name, "s3.json"), stop_file=self.stop)
        job = dict(JOB, description="We need an engineer.")
        self.panel.update(job=A.job_info(job))
        ap.summarize(job)
        self.assertEqual(self.panel.data["job"]["summary"], "We need an engineer.")

    def test_the_panel_shows_a_notice_when_a_posting_was_dead(self):
        tracker, said = Tracker(), []
        ap = A.Applier({"contact": {}}, dict(SETTINGS), tracker, said.append, self.commands, lambda: FakeSession([{"status": "closed", "reason": "Position filled"}]),
                       None, None, state_path=Path(self.tmp.name, "s4.json"), stop_file=self.stop, staging_root=Path(self.tmp.name, "stage4"), panel=self.panel,
                       resume_path=self.resume(Path(self.tmp.name)))
        ap.run([JOB])
        data = json.loads(self.get(f"/status?t={self.token}")[1])
        self.assertEqual(len(data["notices"]), 1)
        self.assertIn("previous posting was dead", data["notices"][0]["text"])
        self.assertIn("Engineer at Acme", data["notices"][0]["text"])
        self.assertEqual(data["counts"]["closed"], 1)
        self.assertIn("Dead postings removed", self.get(f"/?t={self.token}")[1])

    def test_the_applier_reports_its_progress_to_the_panel(self):
        tracker, said = Tracker(), []
        ap = A.Applier({"contact": {}}, dict(SETTINGS), tracker, said.append, self.commands, lambda: FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}]),
                       None, None, state_path=Path(self.tmp.name, "s.json"), stop_file=self.stop, staging_root=Path(self.tmp.name, "stage"), panel=self.panel, resume_path=self.resume(Path(self.tmp.name)))
        ap.run([JOB])
        data = json.loads(self.get(f"/status?t={self.token}")[1])
        self.assertEqual(data["phase"], "done")
        self.assertEqual(data["counts"]["applied"], 1)
        self.assertEqual(data["job"]["company"], "Acme")


class RatingTests(unittest.TestCase):
    def runner(self, sessions, days=30):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name, "gd.json")
        self.made = []

        def factory():
            sess = sessions.pop(0)
            self.made.append(sess)
            return sess
        return A.rating_runner(dict(A.DEFAULTS, glassdoor_cache_days=days), self.cache, factory)

    def test_a_found_rating_is_read_cached_and_not_asked_again(self):
        run = self.runner([FakeSession([{"found": True, "matched": "Acme Health", "rating": 3.9, "reviews": "2.1K", "recommend": "78%", "url": "https://g/x"}])])
        got = run(JOB)
        self.assertEqual((got["found"], got["rating"], got["reviews"], got["recommend"]), (True, 3.9, "2.1K", "78%"))
        self.assertIn("glassdoor.com/Search", self.made[0].sent[0])
        self.assertIn("Acme", self.made[0].sent[0])
        self.assertTrue(self.made[0].closed)
        self.assertEqual(run(dict(JOB, company="ACME"))["rating"], 3.9)          # the cache is by company, not by job; no second session
        self.assertEqual(len(self.made), 1)

    def test_a_login_wall_or_failure_is_not_found_and_never_an_error(self):
        run = self.runner([FakeSession([{"found": False, "why": "login wall"}])])
        self.assertEqual((run(JOB)["found"], run(JOB)["why"]), (False, "login wall"))
        run = self.runner([FakeSession([UserError("Chrome is not connected", "cli_failed")])])
        got = run(JOB)
        self.assertFalse(got["found"])
        self.assertIn("Chrome is not connected", got["why"])
        self.assertTrue(self.made[0].closed)

    def test_the_session_can_only_use_the_browser(self):
        args = A.rating_args("m", Path("s.txt"))
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--allowedTools") + 1], "mcp__claude-in-chrome")
        self.assertIn("Do not sign in", A.RATING_SYSTEM)

    def test_the_panel_card_shows_the_rating_and_always_links_to_glassdoor(self):
        info = A.job_info(JOB)
        self.assertIsNone(info["glassdoor"])
        self.assertIn("glassdoor.com", info["glassdoor_url"])
        run = self.runner([FakeSession([{"found": True, "rating": 4.1, "reviews": "500", "matched": "Acme", "url": "u"}])])
        panel_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(panel_tmp.cleanup)
        panel = A.Panel(A.Commands(keyboard=False), Path(panel_tmp.name, "stop"), 5, port=0)
        self.addCleanup(panel.close)
        panel.update(job=info)
        ap = A.Applier({"contact": {}}, dict(SETTINGS), Tracker(), lambda *_: None, A.Commands(keyboard=False), None, None, None, panel=panel,
                       state_path=Path(panel_tmp.name, "s.json"), stop_file=Path(panel_tmp.name, "stop"), rating_fn=run)
        ap.rate(JOB)
        self.assertEqual(panel.data["job"]["glassdoor"]["rating"], 4.1)
        import urllib.request
        page = urllib.request.urlopen(panel.url, timeout=5).read().decode()
        self.assertIn("Glassdoor", page)


class SessionTests(unittest.TestCase):
    def session(self, **env):
        import os
        import sys
        e = dict(os.environ, **env)
        return A.Session([str(Path(__file__).parent / "fake_claude_stream.py")], [sys.executable], e, tempfile.gettempdir())

    def test_one_process_answers_several_messages(self):
        s = self.session()
        try:
            s.send("fill it")
            self.assertEqual(A.extract_json_reply(s.wait_result(10, lambda: False))["status"], "ready_for_review")
            s.send("check")
            self.assertEqual(A.extract_json_reply(s.wait_result(10, lambda: False))["state"], "submitted")
        finally:
            s.close()

    def test_a_dead_session_is_an_error_and_a_stop_request_ends_the_wait(self):
        s = self.session(FAKE_STREAM_DIE="1")
        try:
            s.send("fill it")
            s.wait_result(10, lambda: False)
            s.send("check")
            with self.assertRaises(UserError):
                s.wait_result(10, lambda: False)
        finally:
            s.close()
        s = self.session()
        try:
            with self.assertRaises(A.Stopped):
                s.wait_result(10, lambda: True)
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
