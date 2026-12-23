"""Offline tests for agentfilters.py: the company, title and place filters for one run of the apply agent."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import agentfilters as af
import userdata


def job(company="Acme Corp", title="Risk Analyst", location="Austin, TX", score=80, description=""):
    return {"id": f"{company}-{title}", "company": company, "title": title, "location": location, "score": score, "description": description}


class CleanTests(unittest.TestCase):
    def test_everything_has_a_value_and_junk_is_dropped(self):
        f = af.clean({"companies_only": "Stripe, stripe\nBlock", "title_words": [" analyst ", "", None, "Analyst"], "remote_only": "yes",
                      "min_score": "70", "max_per_company": "3", "limit": "9999"})
        self.assertEqual(f["companies_only"], ["Stripe", "Block"])
        self.assertEqual(f["title_words"], ["analyst"])
        self.assertIs(f["remote_only"], False)             # only a real true counts
        self.assertEqual((f["min_score"], f["max_per_company"], f["limit"]), (70, 3, 200))
        self.assertEqual(af.clean("nonsense"), af.clean({}))
        self.assertEqual(af.clean({})["limit"], 10)

    def test_active_ignores_the_limit(self):
        self.assertFalse(af.active(af.clean({"limit": 50})))
        self.assertTrue(af.active(af.clean({"title_words": ["x"]})))
        self.assertTrue(af.active(af.clean({"min_score": 0})))
        self.assertTrue(af.active(af.clean({"max_per_company": 2})))


class MatchTests(unittest.TestCase):
    def test_company_lists_use_whole_words(self):
        only = af.clean({"companies_only": ["Meta"]})
        self.assertIsNone(af.reject_reason(job(company="Meta Platforms"), only))
        self.assertIsNotNone(af.reject_reason(job(company="Metabase"), only))
        never = af.clean({"companies_never": ["booz allen"]})
        self.assertIsNotNone(af.reject_reason(job(company="Booz Allen Hamilton"), never))
        self.assertIsNone(af.reject_reason(job(company="Acme"), never))

    def test_title_words_match_at_the_start_of_a_word(self):
        want = af.clean({"title_words": ["analyst", "engineer"]})
        for title, ok in (("Senior Analysts", True), ("Engineering Manager", True), ("Data Scientist", False), ("Subanalyst", False)):
            self.assertEqual(af.reject_reason(job(title=title), want) is None, ok, title)
        self.assertIsNotNone(af.reject_reason(job(title="Intern, Risk"), af.clean({"title_exclude": ["intern"]})))

    def test_places_are_whole_words(self):
        only = af.clean({"locations_only": ["Texas", "TX"]})
        self.assertIsNone(af.reject_reason(job(location="Austin, TX"), only))
        self.assertIsNone(af.reject_reason(job(location="Dallas, Texas, United States"), only))
        self.assertIsNotNone(af.reject_reason(job(location="Portland, OR"), only))
        self.assertIsNotNone(af.reject_reason(job(location="Remote - Texas"), af.clean({"locations_exclude": ["Texas"]})))

    def test_minimum_score_and_remote(self):
        self.assertIsNotNone(af.reject_reason(job(score=69), af.clean({"min_score": 70})))
        self.assertIsNone(af.reject_reason(job(score=70), af.clean({"min_score": 70})))
        self.assertIsNotNone(af.reject_reason(job(score=None), af.clean({"min_score": 70})))
        remote = af.clean({"remote_only": True})
        self.assertIsNone(af.reject_reason(job(location="Remote - US"), remote))
        self.assertIsNotNone(af.reject_reason(job(location="Austin, TX"), remote))

    def test_filter_rows_counts_why(self):
        rows = [job("A", "Risk Analyst"), job("B", "Intern"), job("C", "Intern"), job("D", "Chef")]
        kept, why = af.filter_rows(rows, af.clean({"title_words": ["analyst", "intern"], "title_exclude": ["intern"]}))
        self.assertEqual([r["company"] for r in kept], ["A"])
        self.assertEqual(why["title has an unwanted word"], 2)
        self.assertEqual(why["title has none of the wanted words"], 1)

    def test_cap_per_company_keeps_the_best_first(self):
        rows = [job("A", "1"), job("a", "2"), job("B", "3"), job("A", "4")]
        self.assertEqual([r["title"] for r in af.cap_per_company(rows, 2)], ["1", "2", "3"])
        self.assertEqual(len(af.cap_per_company(rows, 0)), 4)


class StorageAndArgsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = mock.patch.object(userdata, "BASE", Path(self.tmp.name))
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def test_save_and_load_per_profile(self):
        self.assertEqual(af.load(5), af.clean({}))
        self.assertFalse((Path(self.tmp.name) / "5").exists())            # reading makes no folder
        af.save(5, {"companies_only": ["Stripe"], "max_per_company": 2})
        self.assertEqual(af.load(5)["companies_only"], ["Stripe"])
        self.assertEqual(af.load(6), af.clean({}))
        (Path(self.tmp.name) / "5" / af.FILE).write_text("{broken", encoding="utf-8")
        self.assertEqual(af.load(5), af.clean({}))

    def test_from_args(self):
        af.save(5, {"title_words": ["analyst"]})
        none = SimpleNamespace(company=None, not_company=None, title=None, not_title=None, location=None, not_location=None, remote_only=False, saved_filters=False)
        self.assertFalse(af.active(af.from_args(none, 5)))                           # a plain `apply` has no filters
        saved = SimpleNamespace(**{**vars(none), "saved_filters": True})
        self.assertEqual(af.from_args(saved, 5)["title_words"], ["analyst"])
        typed = SimpleNamespace(**{**vars(saved), "company": ["Stripe"]})           # what is typed wins over what is saved
        got = af.from_args(typed, 5)
        self.assertEqual((got["companies_only"], got["title_words"]), (["Stripe"], []))
        self.assertEqual(af.from_args(SimpleNamespace(), None), af.clean({}))


if __name__ == "__main__":
    unittest.main()
