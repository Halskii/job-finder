import json
import time
import types
import yaml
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
SETTINGS = dict(A.DEFAULTS, autopilot=True, tailor=False, poll_seconds=0, review_timeout_minutes=1, max_applications=5)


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

    def allow_email(self, ap, email="jphall33904@gmail.com", on=True):
        ap.applicant = {"contact": {"email": email}, "permissions": {"read_email_codes": on}}

    def test_an_emailed_code_after_submitting_is_read_from_gmail_when_allowed_then_the_confirmation_counts(self):
        need = {"state": "submitted_needs_verification", "evidence": "enter the code we emailed", "kind": "email"}
        ap = self.make(FakeSession([OPEN, READY, need, {"state": "done", "reason": "entered"}, {"state": "submitted", "evidence": "Thank you for applying"}]))
        self.allow_email(ap)
        self.go(ap)
        self.assertEqual(len(self.tracker.applied), 1)
        self.assertEqual(self.tracker.flagged, [])
        self.assertIn("Gmail", self.session.sent[3])
        self.assertIn("EMAIL CODES", A.SYSTEM)

    def test_the_emailed_code_is_not_touched_without_permission_or_for_a_non_gmail_address_or_by_text(self):
        need = {"state": "submitted_needs_verification", "evidence": "enter the code", "kind": "email"}
        for email, on, kind in (("jphall33904@gmail.com", False, "email"), ("me@example.com", True, "email"), ("jphall33904@gmail.com", True, "other")):
            ap = self.make(FakeSession([OPEN, READY, dict(need, kind=kind)]))
            self.allow_email(ap, email, on)
            self.go(ap)
            self.assertEqual(self.tracker.applied, [], (email, on, kind))
            self.assertEqual(len(self.tracker.flagged), 1)
            self.assertEqual(len(self.session.sent), 3)           # open, application, one check: Gmail was never opened

    def test_a_failed_email_code_is_flagged_and_never_applied(self):
        need = {"state": "submitted_needs_verification", "evidence": "enter the code", "kind": "email"}
        ap = self.make(FakeSession([OPEN, READY, need, {"state": "failed", "reason": "Gmail asked for a password"}]))
        self.allow_email(ap)
        self.go(ap)
        self.assertEqual(self.tracker.applied, [])
        self.assertEqual(len(self.tracker.flagged), 1)
        self.assertIn("Gmail asked for a password", self.tracker.flagged[0][1])

    def test_the_answers_the_person_filled_in_are_read_back_saved_and_used_for_the_next_job(self):
        need = dict(READY, needs_you=["Conflict of Interest (options: Yes / No)", "Date of birth"])
        got = {"answers": [{"question": "Conflict of Interest", "answer": "No"}, {"question": "Date of birth", "answer": "1/1/1990"}]}
        ap = self.make(FakeSession([OPEN, need, got, {"state": "submitted", "evidence": "ok"}]), keys=[None, None, "l"])
        ap.applicant_file = Path(self.tmp.name, "applicant.yaml")
        ap.applicant_file.write_text('contact:\n  email: "a@b.c"\ncustom_answers: {}\n')
        self.go(ap)
        self.assertIn("READ ONLY", self.session.sent[2])
        self.assertIn("Conflict of Interest", self.session.sent[2])
        self.assertEqual(yaml.safe_load(ap.applicant_file.read_text())["custom_answers"], {"Conflict of Interest": "No"})   # the date of birth is never saved
        self.assertEqual(ap.applicant["custom_answers"], {"Conflict of Interest": "No"})
        self.assertTrue(any("Saved for next time" in line for line in self.said))
        self.assertTrue(any("Save the answers I filled in" in line for line in self.said))
        self.assertEqual(len(self.tracker.applied), 1)

    def test_pressing_save_with_nothing_left_for_you_saves_nothing(self):
        ap = self.make(FakeSession([OPEN, dict(READY, needs_you=[]), {"state": "submitted", "evidence": "ok"}]), keys=[None, None, "l"])
        ap.applicant_file = Path(self.tmp.name, "applicant.yaml")
        ap.applicant_file.write_text('contact: {}\n')
        self.go(ap)
        self.assertEqual(ap.applicant_file.read_text(), 'contact: {}\n')
        self.assertEqual(len(self.session.sent), 3)

    def manual(self, ap):
        ap.settings["autopilot"] = False
        return ap

    def test_with_autopilot_off_the_job_waits_for_apply_before_anything_starts(self):
        ap = self.manual(self.make(FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}]), keys=[None, None, "g"]))
        self.go(ap)
        self.assertEqual(len(self.tracker.applied), 1)
        self.assertTrue(any("Waiting for you" in line for line in self.said))
        ap = self.manual(self.make(FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}]), keys=["g"]))
        phases = []
        ap.phase = lambda phase, **f: phases.append(phase)
        self.go(ap)
        self.assertEqual(phases[:5], ["starting", "waiting", "checking", "preparing", "filling"])          # the page never says "waiting" once the job has started
        self.assertEqual(self.session.sent[0].count("STEP 1 OF 2"), 1)

    def test_no_database_transaction_is_left_open_while_the_agent_waits_on_you_or_chrome(self):
        class Conn:
            commits = 0

            def commit(self):
                Conn.commits += 1
        ap = self.manual(self.make(FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}]), keys=["g"]))
        ap.conn = Conn()
        waits = []
        real = ap.wait_for_go
        ap.wait_for_go = lambda job: (waits.append(Conn.commits), real(job))[1]
        self.go(ap)
        self.assertGreaterEqual(waits[0], 1)                # committed before it started waiting for the Apply press
        self.assertGreaterEqual(Conn.commits, 2)            # and again before the long wait for you to review

    def test_skip_while_waiting_drops_the_job_without_opening_chrome(self):
        ap = self.manual(self.make(FakeSession([OPEN, READY]), keys=["s"]))
        self.go(ap)
        self.assertEqual(self.session.sent, [])
        self.assertEqual(ap.state[JOB["id"]]["outcome"], "passed")

    def test_turning_autopilot_on_while_waiting_lets_the_queue_run_by_itself(self):
        two = [JOB, dict(JOB, id="gh:acme:2", title="Next")]
        sessions = [FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}]), FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}])]
        ap = self.manual(self.make(sessions[0], keys=["a"]))
        ap.session_factory = lambda: sessions.pop(0)
        self.go(ap, two)
        self.assertEqual(len(self.tracker.applied), 2)          # one press of autopilot, no Apply press at all
        self.assertTrue(ap.autopilot_on())

    def test_stop_while_waiting_ends_the_run_and_leaves_the_job_alone(self):
        ap = self.manual(self.make(FakeSession([OPEN, READY]), keys=["q"]))
        self.go(ap)
        self.assertEqual((self.session.sent, self.tracker.applied, self.tracker.flagged), ([], [], []))
        self.assertNotIn(JOB["id"], ap.state)

    def test_stop_after_this_job_finishes_the_job_in_progress_first(self):
        two = [JOB, dict(JOB, id="gh:acme:2", title="Next")]
        ap = self.make(FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}]), keys=[None, "q"])
        self.go(ap, two)
        self.assertEqual(len(self.tracker.applied), 1)          # the first job was carried through to its confirmation, and the second never started
        self.assertNotIn("gh:acme:2", ap.state)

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

    def test_a_form_asking_a_question_on_the_skip_list_is_skipped_not_flagged(self):
        ap = self.make(FakeSession([OPEN, {"status": "skip", "reason": "it asks for a rationale for the high school performance selections"}]))
        self.go(ap)
        self.assertEqual((self.tracker.applied, self.tracker.flagged), ([], []))
        self.assertEqual(ap.state[JOB["id"]]["outcome"], "passed")
        self.assertIn("high school", ap.state[JOB["id"]]["note"])
        self.assertEqual(ap.counts["passed"], 1)
        self.assertTrue(self.session.closed)
        self.assertIn("skip", A.FILL_STATES)
        self.assertIn("passed", A.LOCKED)                            # a later run does not open it again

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

    def test_a_slow_rating_lookup_is_dropped_when_the_job_starts_and_never_delays_it(self):
        ap = self.manual(self.make(FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}]), keys=["g"]))
        seen = {}

        def slow(job, should_stop=None):
            end = time.time() + 30
            while time.time() < end and not should_stop():
                time.sleep(0.02)
            seen["stopped"] = should_stop()
            return {"found": False, "why": "still looking"}
        ap.rating_fn = slow
        t0 = time.time()
        self.go(ap)
        self.assertLess(time.time() - t0, 5)                       # not the 30 seconds the lookup wanted
        self.assertTrue(seen["stopped"])
        self.assertEqual(len(self.tracker.applied), 1)

    def test_on_autopilot_the_lookup_gets_a_few_seconds_and_no_more(self):
        ap = self.make(FakeSession([OPEN, READY, {"state": "submitted", "evidence": "ok"}]))
        ap.settings["glassdoor_wait_seconds"] = 0.3
        ap.rating_fn = lambda job, should_stop=None: ([time.sleep(0.02) for _ in range(500) if not should_stop()], {"found": True, "rating": 1.0})[1]
        t0 = time.time()
        self.go(ap)
        self.assertLess(time.time() - t0, 5)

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


class LearnTests(unittest.TestCase):
    def file(self, text, crlf=False):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = Path(d.name, "applicant.yaml")
        path.write_bytes((text.replace("\n", "\r\n") if crlf else text).encode())
        return path

    def test_only_safe_new_answers_are_kept(self):
        pairs = [{"question": "Conflict of Interest", "answer": "No"}, {"question": "Social Security Number", "answer": "123"},
                 {"question": "Date of birth", "answer": "x"}, {"question": "Blank", "answer": ""}, {"question": "Essay", "answer": "x" * 500},
                 {"question": "conflict of interest", "answer": "Yes"}, "junk"]
        self.assertEqual(A.clean_answer_pairs(pairs), [{"question": "Conflict of Interest", "answer": "No"}])
        self.assertEqual(A.clean_answer_pairs([{"question": "Pronouns", "answer": "He/Him"}], known=["pronouns"]), [])

    def test_answers_are_added_to_the_file_without_touching_the_rest_and_replaced_when_the_question_repeats(self):
        for crlf in (False, True):
            path = self.file('contact:\n  email: "a@b.c"   # keep this comment\nextra:\n  pronouns: ""\ncustom_answers: {}   # old note\n                     #   "x": "y"\n', crlf)
            table = A.save_custom_answers(path, [{"question": "Drug test?", "answer": "Yes"}])
            self.assertEqual(table, {"Drug test?": "Yes"})
            raw = path.read_bytes().decode()
            self.assertEqual("\r\n" in raw, crlf)
            data = yaml.safe_load(raw)
            self.assertEqual(data["custom_answers"], {"Drug test?": "Yes"})
            self.assertEqual(data["contact"]["email"], "a@b.c")
            self.assertIn("# keep this comment", raw)
            A.save_custom_answers(path, [{"question": "Relocate?", "answer": "No"}, {"question": "drug test?", "answer": "No"}])
            self.assertEqual(yaml.safe_load(path.read_text())["custom_answers"], {"Relocate?": "No", "drug test?": "No"})

    def test_a_file_without_the_section_gets_one(self):
        path = self.file('contact:\n  email: "a@b.c"\n')
        A.save_custom_answers(path, [{"question": "Q", "answer": 'He said "hi"'}])
        self.assertEqual(yaml.safe_load(path.read_text())["custom_answers"], {"Q": 'He said "hi"'})


class RetitleTests(unittest.TestCase):
    CFG = {"titles": ["Software Engineer", "Backend Developer"], "exclude_title_words": ["senior", "staff"], "gov_titles": ["Systems Analyst"], "retail_titles": []}

    def rows(self):
        def row(i, title, status="new", source="greenhouse"):
            return {"id": i, "title": title, "status": status, "source": source, "score": 80, "company": "Acme", "url": "u", "location": "Austin, TX"}
        return [row("a", "Software Engineer II"), row("b", "Pharmacy Technician"), row("c", "Senior Software Engineer"), row("d", "Barista", "saved"),
                row("e", "Barista", "applied"), row("f", "Barista", "skipped"), row("g", "Barista", "new", "manual"), row("h", "Systems Analyst I"),
                row("i", "Backend Developer")]

    def test_only_new_jobs_whose_title_no_longer_fits_are_picked(self):
        import main
        ids = [r["id"] for r in main.off_list_jobs(self.rows(), self.CFG)]
        self.assertEqual(ids, ["b", "c"])          # kept: matching titles, a government title, applied, trashed, saved, and the hand-pasted job
        ids = [r["id"] for r in main.off_list_jobs(self.rows(), self.CFG, include_saved=True)]
        self.assertEqual(ids, ["b", "c", "d"])

    def test_the_command_lists_first_and_only_moves_to_saved_and_parks_with_move(self):
        import db
        import main
        moved, said = [], []
        old_set, old_log = db.set_status_exact, main.log
        db.set_status_exact = lambda conn, jid, status, note="": moved.append((jid, status, note))

        class Conn:
            def execute(self, sql, args=()):
                return types.SimpleNamespace(fetchall=lambda: Retitle.rows())
        Retitle = self
        main.log = said.append
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old_file, A.STATE_FILE = A.STATE_FILE, Path(tmp.name, "state.json")
        self.addCleanup(lambda: setattr(A, "STATE_FILE", old_file))
        try:
            main.cmd_retitle(types.SimpleNamespace(include_saved=False, move=False), self.CFG, {}, Conn())
            self.assertEqual(moved, [])
            self.assertTrue(any("--move" in line for line in said))
            main.cmd_retitle(types.SimpleNamespace(include_saved=False, move=True), self.CFG, {}, Conn())
            self.assertEqual([(m[0], m[1]) for m in moved], [("b", "saved"), ("c", "saved")])
            self.assertIn("no longer matches", moved[0][2])
            state = A.load_state()
            self.assertEqual({k: v["outcome"] for k, v in state.items()}, {"b": "parked", "c": "parked"})
            self.assertEqual([r["id"] for r in A.pick_jobs(self.rows(), state, {}, 99)], ["a", "g", "h", "i"])   # the agent leaves them out, with every job that is not marked new
            self.assertIn("parked by `retitle`", A.left_out_reason(self.rows()[1], state, {}))
            moved.clear()
            main.cmd_retitle(types.SimpleNamespace(include_saved=True, move=True), self.CFG, {}, Conn())
            self.assertEqual(moved, [("d", "saved", "")])          # already parked ones are not moved twice; your own saved job keeps its note
        finally:
            db.set_status_exact, main.log = old_set, old_log


class ReportModelTests(unittest.TestCase):
    KNOWN = {"claude-sonnet-5-5": 900, "claude-opus-5-5": 120, "claude-haiku-5-5": 0}

    def test_a_short_name_picks_the_model_and_nothing_means_the_one_shown_in_the_app(self):
        self.assertEqual(A.pick_model("", self.KNOWN, "claude-sonnet-5-5"), "claude-sonnet-5-5")
        self.assertEqual(A.pick_model(None, self.KNOWN, "claude-sonnet-5-5"), "claude-sonnet-5-5")
        self.assertEqual(A.pick_model("opus", self.KNOWN, "claude-sonnet-5-5"), "claude-opus-5-5")
        self.assertEqual(A.pick_model("Claude-Opus-5-5", self.KNOWN, "claude-sonnet-5-5"), "claude-opus-5-5")

    def test_a_name_that_fits_none_or_several_or_a_model_with_no_scores_is_explained(self):
        for wanted, words in (("gpt", "No scoring model matches"), ("claude", "More than one"), ("haiku", "has not scored any")):
            with self.assertRaises(UserError) as cm:
                A.pick_model(wanted, self.KNOWN, "claude-sonnet-5-5")
            self.assertIn(words, cm.exception.message)
            self.assertIn("claude-opus-5-5 (120 jobs scored)", cm.exception.message)

    def test_the_other_models_report_is_read_from_its_own_scores(self):
        import db
        asked = []

        class Conn:
            user_id = 7

            def execute(self, sql, args=()):
                asked.append((sql, args))
                row = {"model": "claude-sonnet-5-5"}
                return types.SimpleNamespace(fetchone=lambda: row, fetchall=lambda: [{"id": "x", "score": 91}])
        rows = db.top_for_model(Conn(), 50, 60, "claude-opus-5-5")
        sql, args = asked[-1]
        self.assertEqual(rows, [{"id": "x", "score": 91}])
        self.assertIn("JOIN job_scores s", sql)
        self.assertIn("s.score AS score", sql)
        self.assertIn("j.status IN ('new','saved') AND j.closed_at IS NULL", sql)          # the same jobs the report shows, only ranked by another model
        self.assertEqual(args, (7, "claude-opus-5-5", 60, 50))
        asked.clear()
        db.top_for_model(Conn(), 50, 60, "claude-sonnet-5-5")                              # the model shown in the app: the ordinary report
        self.assertNotIn("job_scores", asked[-1][0])
        asked.clear()
        db.top_for_model(Conn(), 50, 60, None)
        self.assertNotIn("job_scores", asked[-1][0])


class HelperTests(unittest.TestCase):
    def test_an_avoided_company_matches_whole_words_only(self):
        applicant = {"avoid": {"companies": ["Meta", "General Motors", "SpaceX"]}}
        row = lambda company: {"id": "x", "company": company, "location": "Austin, TX", "status": "new"}
        for company in ("Meta", "Meta Platforms, Inc.", "General Motors", "SpaceX", "spacex"):
            self.assertIn("avoided company", A.left_out_reason(row(company), {}, applicant) or "", company)
        for company in ("Metabase", "Metadata Corp", "Gem Motors"):
            self.assertIsNone(A.left_out_reason(row(company), {}, applicant), company)

    def test_the_workday_password_goes_only_into_workday_tasks_and_not_into_the_general_data(self):
        applicant = {"contact": {"email": "a@b.c"}, "accounts": {"workday_password": "pw-Secret-1"}}
        files = {"resume": "r.pdf"}
        wd = A.job_prompt({"id": "wd:acme:R1", "company": "Acme", "title": "T", "location": "", "url": "https://acme.wd1.myworkdayjobs.com/x/job/R1"}, applicant, files)
        self.assertEqual(wd.count("pw-Secret-1"), 1)                  # once, in the WORKDAY ACCOUNT block, not again in the dumped data
        self.assertIn("WORKDAY ACCOUNT", wd)
        self.assertNotIn("accounts:", wd)
        other = A.job_prompt({"id": "gh:x:1", "company": "X", "title": "T", "location": "", "url": "https://boards.greenhouse.io/x/jobs/1"}, applicant, files)
        self.assertNotIn("pw-Secret-1", other)
        none = A.job_prompt({"id": "wd:acme:R1", "company": "Acme", "title": "T", "location": "", "url": "https://acme.wd1.myworkdayjobs.com/x/job/R1"},
                            {"contact": {"email": "a@b.c"}}, files)
        self.assertNotIn("WORKDAY ACCOUNT", none)

    def test_extract_json_tolerates_fences_and_text(self):
        self.assertEqual(A.extract_json('Sure.\n```json\n{"a": {"b": "}"}}\n```'), {"a": {"b": "}"}})
        with self.assertRaises(ValueError):
            A.extract_json("no json here")

    def test_every_job_left_out_of_the_queue_is_listed_with_its_reason(self):
        rows = [{"id": "1", "score": 95, "title": "A", "company": "Acme", "location": "Remote, CA"},
                {"id": "2", "score": 93, "title": "B", "company": "Evil Corp", "location": "Austin, TX"},
                {"id": "3", "score": 90, "title": "C", "company": "Fine", "location": "Austin, TX"},
                {"id": "4", "score": 88, "title": "D", "company": "Done", "location": "Austin, TX"},
                {"id": "5", "score": 85, "title": "E", "company": "Fine", "location": "Round Rock, TX"}]
        applicant = {"avoid": {"companies": ["evil"], "locations": ["California"]}}
        state = {"4": {"outcome": "trashed"}}
        lines = A.left_out_lines(rows, state, applicant, 4)
        self.assertEqual(len(lines), 3)
        self.assertIn("avoided location (California)", lines[0])
        self.assertIn("avoided company (evil)", lines[1])
        self.assertIn("apply_state.json", lines[2])
        self.assertEqual([r["id"] for r in A.pick_jobs(rows, state, applicant, 9)], ["3", "5"])

    def test_only_unmarked_jobs_are_queued_unless_one_is_asked_for_by_name(self):
        rows = [dict(JOB, id="n", status="new"), dict(JOB, id="s", status="saved"), dict(JOB, id="x", status="skipped")]
        self.assertEqual([r["id"] for r in A.pick_jobs(rows, {}, {}, 9)], ["n"])
        self.assertIn("marked saved", A.left_out_reason(rows[1], {}, {}))
        self.assertEqual([r["id"] for r in A.pick_jobs(rows[1:2], {}, {}, 9, only_new=False)], ["s"])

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
        self.panel = A.Panel(self.commands, self.stop, 10, port=0, autopilot=True)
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

    def test_the_apply_and_autopilot_buttons_work_and_show_in_the_status(self):
        code, page = self.get(f"/?t={self.token}")
        self.assertIn("Apply to this job", page)
        self.assertIn("Autopilot", page)
        self.assertTrue(json.loads(self.get(f"/status?t={self.token}")[1])["autopilot"])           # this panel was started in autopilot
        self.assertEqual(self.post({"t": self.token, "cmd": "autopilot", "on": False}), 200)
        self.assertFalse(self.panel.autopilot)
        self.assertFalse(json.loads(self.get(f"/status?t={self.token}")[1])["autopilot"])
        self.assertEqual(self.post({"t": self.token, "cmd": "go"}), 200)
        self.assertEqual(self.commands.get(1), "g")
        self.assertEqual(self.post({"t": "wrong", "cmd": "autopilot", "on": True}), 403)
        self.assertFalse(self.panel.autopilot)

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
        panel = A.Panel(A.Commands(keyboard=False), Path(panel_tmp.name, "stop"), 5, port=0, autopilot=True)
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
