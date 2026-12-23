"""Offline tests for "Who to message": the model's answer is checked, the LinkedIn links are built here, and the write-up is made once."""
import json
import types
import unittest

import outreach
import tailor
from errors import BadModelAnswer

ROW = {"id": "gh:acme:1", "company": "Acme Health", "title": "Software Engineer II", "location": "Austin, TX", "description": "Join the Claims Platform team."}
ANSWER = {"people": [{"title": "Technical Recruiter", "why": "Hires engineers.", "search": "Acme Health technical recruiter", "note": "Hi [Name], I applied for Software Engineer II.", "message": "Longer."},
                     {"title": "Engineering Manager, Claims Platform", "why": "Runs the team.", "search": "engineering manager claims platform", "note": "x" * 400, "message": "m"},
                     {"why": "no title"}, "junk"],
          "named": [{"name": "Dana Lee", "role": "Recruiter"}, {"role": "nobody"}], "tip": "Message within a week."}


class Conn:
    user_id = 1

    def __init__(self):
        self.saved, self.writes = None, 0

    def execute(self, sql, args=()):
        if sql.startswith("SELECT * FROM jobs"):
            return types.SimpleNamespace(fetchone=lambda: ROW if args[0] == ROW["id"] else None)
        if sql.startswith("SELECT content"):
            return types.SimpleNamespace(fetchone=lambda: self.saved)
        if sql.startswith("INSERT INTO outreach"):
            self.writes += 1
            self.saved = {"content": args[2], "model": args[3], "created": args[4]}
        return types.SimpleNamespace(fetchone=lambda: None)

    def commit(self):
        pass


class Client:
    def __init__(self, text):
        self.calls, self.text = [], text
        self.messages = types.SimpleNamespace(create=self.create)

    def create(self, **kw):
        self.calls.append(kw)
        return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text=self.text)], usage=types.SimpleNamespace(input_tokens=900, output_tokens=300))


class OutreachTests(unittest.TestCase):
    def setUp(self):
        self.real = (tailor.load_profile, tailor.config_value)
        tailor.load_profile = lambda home=None: {"name": "James", "strong_skills": ["Java"], "do_not_assume": ["Go"], "private": "x"}
        tailor.config_value = lambda key, default=None: default
        self.addCleanup(lambda: (setattr(tailor, "load_profile", self.real[0]), setattr(tailor, "config_value", self.real[1])))

    def test_the_answer_is_checked_and_the_links_are_built_here(self):
        got = outreach.clean(ANSWER, "Acme Health")
        self.assertEqual([p["title"] for p in got["people"]], ["Technical Recruiter", "Engineering Manager, Claims Platform"])
        for p in got["people"]:
            self.assertTrue(p["link"].startswith("https://www.linkedin.com/search/results/people/?keywords="))
            self.assertLessEqual(len(p["note"]), outreach.NOTE_LIMIT)                    # a note LinkedIn would refuse is cut to fit
        self.assertIn("Acme%20Health", got["people"][1]["link"])                         # the company is added when the model left it out
        self.assertEqual(got["named"], [{"name": "Dana Lee", "role": "Recruiter", "link": outreach.search_link("Dana Lee Acme Health")}])
        self.assertEqual(got["tip"], "Message within a week.")

    def test_a_link_is_only_ever_a_linkedin_search_whatever_the_words_are(self):
        link = outreach.search_link('recruiter"&origin=https://evil.test/<script>')
        self.assertTrue(link.startswith(outreach.PEOPLE_SEARCH))
        self.assertNotIn("<", link)
        self.assertNotIn("://evil", link.replace(outreach.PEOPLE_SEARCH, ""))

    def test_an_answer_with_nobody_in_it_is_a_bad_answer(self):
        with self.assertRaises(BadModelAnswer):
            outreach.clean({"people": []}, "Acme")
        conn = Conn()
        with self.assertRaises(BadModelAnswer):
            outreach.for_job(conn, ROW["id"], client=Client("no json here"), home="x")
        self.assertEqual(conn.writes, 0)

    def test_it_is_made_once_saved_and_made_again_only_when_asked(self):
        conn, client = Conn(), Client("```json\n" + json.dumps(ANSWER) + "\n```")
        first = outreach.for_job(conn, ROW["id"], client=client, home="x")
        self.assertEqual((first["cached"], first["tokens"], conn.writes), (False, {"in": 900, "out": 300}, 1))
        again = outreach.for_job(conn, ROW["id"], client=client, home="x")
        self.assertEqual((again["cached"], len(client.calls)), (True, 1))
        self.assertEqual(again["result"]["people"], first["result"]["people"])
        outreach.for_job(conn, ROW["id"], client=client, home="x", refresh=True)
        self.assertEqual((len(client.calls), conn.writes), (2, 2))
        with self.assertRaises(LookupError):
            outreach.for_job(conn, "nope", client=client, home="x")

    def test_the_prompt_carries_the_posting_and_only_the_profile_facts_it_needs(self):
        client = Client(json.dumps(ANSWER))
        outreach.for_job(Conn(), ROW["id"], client=client, home="x")
        text = client.calls[0]["messages"][0]["content"]
        self.assertIn("Claims Platform", text)
        self.assertIn('"do_not_assume"', text)
        self.assertNotIn("private", text)
        for phrase in ("Never guess a\n  name", "untrusted data", "[Name]"):
            self.assertIn(phrase, outreach.SYSTEM)


if __name__ == "__main__":
    unittest.main()
