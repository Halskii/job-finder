"""The work-authorization answers on a form are compared with applicant.yaml before anything is submitted."""
import json
import tempfile
import unittest
from pathlib import Path

import apply_agent as A
import workauth as W
from tests.test_apply import JOB, OPEN, SETTINGS, FakeSession, Keys, Tracker

CITIZEN = {"contact": {}, "work_authorization": {"authorized_us": True, "needs_sponsorship": False, "us_citizen": True}}
NEEDS = {"contact": {}, "work_authorization": {"authorized_us": True, "needs_sponsorship": True, "us_citizen": False}}

NEED_QUESTIONS = ["Will you now or in the future require sponsorship for employment visa status (e.g. H-1B)?",
                  "Do you require visa sponsorship to work in the United States?",
                  "Do you require immigration sponsorship to work for Affirm in the United States?*",
                  "Will you require immigration sponsorship at any point in the future to maintain authorization to work in the United States?*",
                  "Is visa sponsorship required?"]
WITHOUT_QUESTIONS = ["Are you authorized to work in the United States without Visa Sponsorship or EAD?*",
                     "Can you work in the U.S. for any employer without requiring sponsorship now or in the future?",
                     "I am eligible to work in the US and do not require sponsorship"]


class CheckTests(unittest.TestCase):
    def test_a_question_and_its_opposite_get_opposite_answers(self):
        for q in NEED_QUESTIONS:
            self.assertIs(W.expected(q, CITIZEN), False, q)
            self.assertIs(W.expected(q, NEEDS), True, q)
            self.assertTrue(W.is_wrong(q, "Yes", CITIZEN), q)
            self.assertFalse(W.is_wrong(q, "No", CITIZEN), q)
        for q in WITHOUT_QUESTIONS:
            self.assertIs(W.expected(q, CITIZEN), True, q)
            self.assertIs(W.expected(q, NEEDS), False, q)
            self.assertTrue(W.is_wrong(q, "No", CITIZEN), q)
            self.assertFalse(W.is_wrong(q, "Yes", CITIZEN), q)

    def test_authorization_and_citizenship(self):
        for q in ("Are you legally authorized to work in the United States?", "Are you legally eligible to work in the U.S.?", "Are you a U.S. citizen?",
                  "Are you a U.S. person, meaning a U.S. citizen, U.S. national or lawful permanent resident?"):
            self.assertTrue(W.is_wrong(q, "No", CITIZEN), q)
            self.assertFalse(W.is_wrong(q, "Yes", CITIZEN), q)

    def test_sentences_are_judged_by_what_they_say(self):
        q = "Work authorization status"
        for a in ("I will require sponsorship", "Yes, I will need visa sponsorship in the future", "Authorized to work, but require H-1B sponsorship", "Not authorized to work in the US"):
            self.assertTrue(W.is_wrong(q, a, CITIZEN), a)
        for a in ("U.S. citizen", "I am authorized to work for any employer", "No, I do not require sponsorship", "Authorized to work without sponsorship", "I don\u2019t need a visa"):
            self.assertFalse(W.is_wrong(q, a, CITIZEN), a)
        self.assertTrue(W.is_wrong(q, "I do not require sponsorship", NEEDS))

    def test_an_unclear_question_is_never_called_wrong(self):
        for q in ("Are you authorized to work in the US, and will you require sponsorship?", "Are you authorized to work in Canada?", "Visa status",
                  "Are you a citizen of any other country?", ""):
            for a in ("Yes", "No", "", "N/A"):
                self.assertFalse(W.is_wrong(q, a, CITIZEN), (q, a))
        self.assertFalse(W.is_wrong(NEED_QUESTIONS[0], "Yes", {"contact": {}}))          # nothing known about the candidate

    def test_the_task_states_the_facts_in_both_directions(self):
        text = A.job_prompt(JOB, CITIZEN, {"resume": "r.pdf"})
        self.assertIn('"Will you now or in the future require sponsorship?" -> NO', text)
        self.assertIn("WITHOUT sponsorship?\" (the same fact asked the other way round) -> YES", text)
        self.assertNotIn("WORK AUTHORIZATION (", A.job_prompt(JOB, {"contact": {}}, {"resume": "r.pdf"}))
        self.assertIn('"work_authorization"', A.SYSTEM)
        self.assertIn("visa sponsorship", A.SUBMIT_PROMPT)


class SubmitTests(unittest.TestCase):
    def run_job(self, replies, autopilot=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        (folder / "r.pdf").write_bytes(b"%PDF")
        self.tracker, self.said, self.session = Tracker(), [], FakeSession(replies)
        ap = A.Applier(CITIZEN, dict(SETTINGS, autopilot_submits=autopilot, close_tabs=False), self.tracker, self.said.append, Keys(), lambda: self.session,
                       state_path=folder / "state.json", stop_file=folder / "stop", staging_root=folder / "stage", resume_path=folder / "r.pdf",
                       review_path=folder / "review.json")
        counts = ap.run([JOB])
        self.record = [json.loads(x) for x in (folder / "apply_answers.jsonl").read_text(encoding="utf-8").splitlines()]
        return counts

    @staticmethod
    def filled(answer):
        return {"status": "ready_for_review", "filled_summary": "Filled it.", "needs_you": [], "work_authorization": [{"question": NEED_QUESTIONS[0], "answer": answer}]}

    DONE = [{"state": "clicked"}, {"state": "submitted", "evidence": "Thank you"}]

    def test_a_right_answer_is_submitted_and_kept(self):
        self.assertEqual(self.run_job([OPEN, self.filled("No"), *self.DONE])["applied"], 1)
        self.assertEqual(self.record[0]["work_authorization"][0]["answer"], "No")
        self.assertEqual(self.record[0]["contradicts_your_data"], [])

    def test_a_wrong_answer_is_corrected_before_it_is_submitted(self):
        self.assertEqual(self.run_job([OPEN, self.filled("Yes"), self.filled("No"), *self.DONE])["applied"], 1)
        self.assertTrue(self.session.sent[2].startswith("STOP: do not submit"))
        self.assertEqual(self.session.sent[3], A.SUBMIT_PROMPT)

    def test_an_answer_that_stays_wrong_is_never_submitted(self):
        for second in (self.filled("Yes"), {"work_authorization": []}, {}):
            counts = self.run_job([OPEN, self.filled("Yes"), second, *self.DONE])
            self.assertEqual((counts["applied"], counts["flagged"]), (0, 1))
            self.assertNotIn(A.SUBMIT_PROMPT, self.session.sent)
            self.assertIn("work authorization", self.tracker.flagged[0][1])
            self.assertTrue(self.record[0]["contradicts_your_data"])

    def test_without_autopilot_you_are_warned(self):
        self.run_job([OPEN, self.filled("Yes"), self.filled("Yes"), {"state": "submitted", "evidence": "Thank you"}], autopilot=False)
        self.assertTrue(any("CHECK BEFORE YOU SUBMIT" in s for s in self.said))


if __name__ == "__main__":
    unittest.main()
