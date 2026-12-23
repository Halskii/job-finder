import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import email_scan as E

TODAY = date(2026, 12, 9)


def app(id, company, title, status="applied", applied="2026-12-01"):
    return {"id": id, "company": company, "title": title, "status": status, "applied_at": applied}


class FakeDb:
    def __init__(self, apps):
        self.apps, self.calls = apps, []

    def applications(self, conn):
        return self.apps

    def set_status_exact(self, conn, job_id, status, note=""):
        self.calls.append((job_id, status, note))
        return 1


class FakeClient:
    """Answers the way the model would: a fixed verdict per email id. It records what it was sent."""
    def __init__(self, verdicts):
        self.verdicts, self.sent = verdicts, []
        self.messages = self

    def create(self, *, model, system, messages, **options):
        payload = json.loads(messages[0]["content"])
        self.sent.append(payload)
        results = [dict(email_id=p["email_id"], **self.verdicts.get(p["email_id"], {"kind": "other", "job_id": None, "confidence": "low", "reason": ""})) for p in payload]
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps({"results": results}))], stop_reason="end_turn", usage=SimpleNamespace(input_tokens=1, output_tokens=1))


def mail(id, subject, body, sender="jobs@acme.com", when=date(2026, 12, 5)):
    return E.Mail(id, when, sender, subject, body)


REJ = "Unfortunately we have decided not to move forward with your application."


class NameTests(unittest.TestCase):
    def test_company_names_are_matched_as_whole_words_without_suffixes(self):
        self.assertTrue(E.names_company("Thank you for applying to Acme", "Acme, Inc."))
        self.assertTrue(E.names_company("Your Acme Corp application", "Acme Corporation"))
        self.assertFalse(E.names_company("Thanks from Acmeville", "Acme"))
        self.assertFalse(E.names_company("anything", "Co"))

    def test_the_title_check_ignores_case_and_punctuation(self):
        self.assertTrue(E.title_in("for the Software Engineer, II position", "Software Engineer II"))
        self.assertFalse(E.title_in("for the Data Analyst position", "Software Engineer II"))


class CandidateTests(unittest.TestCase):
    def test_only_rejection_sounding_mail_naming_an_applied_company_after_the_date_is_kept(self):
        apps = [app("a1", "Acme", "Software Engineer")]
        mails = [mail("m1", "Your application to Acme", REJ),
                 mail("m2", "Acme newsletter", "Our latest openings"),                                  # no rejection words
                 mail("m3", "Update", REJ + " Globex", sender="hr@globex.com"),                                               # another company
                 mail("m4", "Your Acme application", REJ, when=date(2026, 11, 1))]                      # before you applied
        self.assertEqual([m.id for m in E.candidates(mails, apps)], ["m1"])


class DecideTests(unittest.TestCase):
    def setUp(self):
        self.one = [app("a1", "Acme", "Software Engineer")]
        self.two = self.one + [app("a2", "Acme", "Data Engineer")]

    def test_a_clear_rejection_for_the_only_job_is_marked(self):
        m = mail("m1", "Acme", REJ); m.jobs = self.one
        self.assertEqual(E.decide(m, {"kind": "rejection", "job_id": "a1", "confidence": "high"})[0], "mark")

    def test_with_two_jobs_the_title_must_be_in_the_email(self):
        m = mail("m1", "Acme", REJ + " Regarding the Data Engineer role."); m.jobs = self.two
        self.assertEqual(E.decide(m, {"kind": "rejection", "job_id": "a2", "confidence": "high"})[0], "mark")
        m2 = mail("m2", "Acme", REJ); m2.jobs = self.two
        self.assertEqual(E.decide(m2, {"kind": "rejection", "job_id": "a2", "confidence": "high"})[0], "review")

    def test_unsure_or_unpicked_goes_to_review_and_other_mail_is_ignored(self):
        m = mail("m1", "Acme", REJ); m.jobs = self.one
        self.assertEqual(E.decide(m, {"kind": "rejection", "job_id": "a1", "confidence": "medium"})[0], "review")
        self.assertEqual(E.decide(m, {"kind": "rejection", "job_id": None, "confidence": "high"})[0], "review")
        self.assertEqual(E.decide(m, {"kind": "other", "job_id": None})[0], "ignore")
        self.assertEqual(E.decide(m, {"kind": "interview", "job_id": "a1", "confidence": "high"})[0], "review")


class ScanTests(unittest.TestCase):
    def run_scan(self, mails, apps, verdicts, dry_run=False, state=None):
        d = Path(tempfile.mkdtemp())
        sp = d / "state.json"
        if state:
            sp.write_text(json.dumps(state))
        fdb, client, said = FakeDb(apps), FakeClient(verdicts), []
        out = E.scan(None, "me@gmail.com", "pw", dry_run=dry_run, say=said.append, client=client, read=lambda *a, **k: mails, state_path=sp, today=TODAY, db=fdb)
        return fdb, client, out, said, sp

    def test_it_marks_a_clear_rejection_and_remembers_the_email(self):
        fdb, client, out, said, sp = self.run_scan([mail("m1", "Your Acme application", REJ)], [app("a1", "Acme", "Software Engineer")],
                                                   {"m1": {"kind": "rejection", "job_id": "a1", "confidence": "high", "reason": "says so"}})
        self.assertEqual([c[:2] for c in fdb.calls], [("a1", "rejected")])
        self.assertIn("m1", json.loads(sp.read_text()))
        fdb2, client2, *_ = self.run_scan([mail("m1", "Your Acme application", REJ)], [app("a1", "Acme", "Software Engineer")], {}, state=json.loads(sp.read_text()))
        self.assertEqual((fdb2.calls, client2.sent), ([], []))                  # seen before: nothing is asked or changed again

    def test_dry_run_changes_nothing_and_saves_nothing(self):
        fdb, client, out, said, sp = self.run_scan([mail("m1", "Your Acme application", REJ)], [app("a1", "Acme", "Software Engineer")],
                                                   {"m1": {"kind": "rejection", "job_id": "a1", "confidence": "high", "reason": ""}}, dry_run=True)
        self.assertEqual(fdb.calls, [])
        self.assertFalse(sp.exists())
        self.assertEqual(len(out["marked"]), 1)

    def test_a_job_id_the_model_made_up_is_not_trusted(self):
        fdb, client, out, said, sp = self.run_scan([mail("m1", "Your Acme application", REJ)], [app("a1", "Acme", "Software Engineer")],
                                                   {"m1": {"kind": "rejection", "job_id": "zzz", "confidence": "high", "reason": ""}})
        self.assertEqual(fdb.calls, [])
        self.assertEqual(len(out["review"]), 1)

    def test_only_open_applications_are_considered_and_mail_that_is_not_a_candidate_is_never_sent(self):
        fdb, client, out, said, sp = self.run_scan([mail("m1", "Newsletter", "hello Acme")], [app("a1", "Acme", "Software Engineer"), app("a2", "Globex", "X", status="rejected")], {})
        self.assertEqual(client.sent, [])


class FakeBox:
    def __init__(self, raw):
        self.raw, self.selected, self.fetches, self.out = raw, [], [], False

    def login(self, user, password):
        self.login_args = (user, password)

    def select(self, name, readonly=False):
        self.selected.append((name, readonly))
        return "OK", [b"1"]

    def search(self, charset, *criteria):
        self.criteria = criteria
        return "OK", [b"1"]

    def fetch(self, uid, what):
        self.fetches.append(what)
        return "OK", [(b"1 (BODY[] {10}", self.raw), b")"]

    def logout(self):
        self.out = True


class ReadTests(unittest.TestCase):
    def test_the_mailbox_is_opened_read_only_and_only_peeked(self):
        raw = (b"From: HR <hr@acme.com>\r\nSubject: Your application\r\nDate: Fri, 05 Dec 2026 10:00:00 -0600\r\nMessage-ID: <abc@x>\r\n"
               b"Content-Type: text/plain\r\n\r\nUnfortunately we will not be moving forward.\r\n")
        box = FakeBox(raw)
        mails = E.read_mail("me@gmail.com", "abcd efgh", date(2026, 12, 1), factory=lambda host: box)
        self.assertEqual(box.login_args, ("me@gmail.com", "abcdefgh"))
        self.assertTrue(all(ro for _, ro in box.selected))
        self.assertTrue(all("PEEK" in w for w in box.fetches))
        self.assertTrue(box.out)
        self.assertEqual((mails[0].id, mails[0].when, mails[0].subject), ("<abc@x>", date(2026, 12, 5), "Your application"))
        self.assertIn("not be moving forward", mails[0].body)


if __name__ == "__main__":
    unittest.main()
