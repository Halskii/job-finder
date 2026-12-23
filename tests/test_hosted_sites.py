"""Employers stored as Oracle Recruiting Cloud and iCIMS boards, and reading a small Workday site whole. No network."""
import unittest
from types import SimpleNamespace
from unittest import mock

import requests

import boards
import discovery
import hosted_sites
import liveness
import main
import retail_oracle
import retail_sitemap
import sources

ORACLE = {"name": "Acme", "host": "acme.fa.us2.oraclecloud.com", "site": "CX_1"}
ICIMS = {"name": "Widget Co", "host": "careers-widget.icims.com"}
TERMS = ["software engineer", "developer", "devops", "data engineer", "backend", "programmer analyst"]


def oracle_page(*titles):
    rows = [{"Id": str(i), "Title": t, "PrimaryLocation": "Austin, TX, United States"} for i, t in enumerate(titles, 1)]
    return {"items": [{"TotalJobsCount": len(rows), "requisitionList": rows}]}


class OracleTests(unittest.TestCase):
    def test_postings_carry_what_the_full_text_needs(self):
        with mock.patch.object(retail_oracle, "_get_json", lambda host, url, delay: oracle_page("Software Engineer")):
            job, = hosted_sites.fetch_oraclehcm(ORACLE, ["software engineer"], 0)
        self.assertEqual((job.id, job.source, job.company), ("oh:acme.fa.us2.oraclecloud.com|CX_1:1", "oraclehcm", "Acme"))
        self.assertIn("/sites/CX_1/job/1", job.url)
        retail_oracle.ORACLE_BOARDS.clear()          # another process (the web app) reads the text later, knowing only the stored posting
        full = {"items": [{"Title": "Software Engineer I", "ExternalDescriptionStr": "<p>Build things</p>"}]}
        with mock.patch.object(retail_oracle, "_get_json", lambda host, url, delay: full):
            sources.fill_detail(job)
        self.assertEqual((job.title, job.company, job.description), ("Software Engineer I", "Acme", "Build things"))

    def test_a_posting_that_was_taken_down_is_closed(self):
        row = {"id": "oh:acme.fa.us2.oraclecloud.com|CX_1:9", "source": "oraclehcm", "company": "Acme", "title": "x", "url": "https://x"}
        with mock.patch.object(retail_oracle, "_get_json", lambda host, url, delay: {"items": []}):
            self.assertEqual(liveness.check_one(row), liveness.CLOSED)
        with mock.patch.object(retail_oracle, "_get_json", side_effect=requests.ConnectionError("down")):
            self.assertEqual(liveness.check_one(row), liveness.UNKNOWN)


class IcimsTests(unittest.TestCase):
    def test_the_sitemap_is_searched_and_the_page_names_the_company(self):
        address = "https://careers-widget.icims.com/jobs/12/software-engineer/job"
        with mock.patch.object(retail_sitemap, "read_sitemaps", lambda site, delay: [(address, "")]):
            job, = hosted_sites.fetch_icims(ICIMS, ["software engineer"], 0)
        self.assertEqual((job.id, job.source, job.company), ("ic:careers-widget.icims.com:12", "icims", "Widget Co"))
        page = ('<script type="application/ld+json">{"@type":"JobPosting","title":"Software Engineer","description":"Text",'
                '"hiringOrganization":{"name":"Widget Holdings"}}</script>')
        response = SimpleNamespace(status_code=200, text=page, raise_for_status=lambda: None)
        with mock.patch.object(sources, "_session", lambda: SimpleNamespace(get=lambda *a, **k: response)):
            sources.fill_detail(job)
        self.assertEqual((job.company, job.description), ("Widget Holdings", "Text"))


class StoredBoardTests(unittest.TestCase):
    def test_identity_and_merging(self):
        self.assertEqual(boards.ident("oraclehcm", ORACLE), "acme.fa.us2.oraclecloud.com|cx_1")
        self.assertEqual(boards.ident("icims", ICIMS), "careers-widget.icims.com")
        merged = discovery.merge_sources({"oraclehcm": [ORACLE]}, {"oraclehcm": [ORACLE, {**ORACLE, "site": "CX_2"}], "icims": [ICIMS]})
        self.assertEqual(([e["site"] for e in merged["oraclehcm"]], merged["icims"]), (["CX_1", "CX_2"], [ICIMS]))

    def test_one_broken_site_does_not_stop_the_others(self):
        def oracle(entry, terms, delay):
            raise requests.ConnectionError("down")
        outcomes, job = [], sources.Job("ic:x:1", "icims", "W", "Developer", "", "u")
        with mock.patch.dict(hosted_sites.FETCHERS, {"oraclehcm": oracle, "icims": lambda entry, terms, delay: [job]}), mock.patch.object(main, "log"):
            jobs = main.collect_hosted({"titles": ["Developer"]}, {"oraclehcm": [ORACLE], "icims": [ICIMS]}, 0, outcomes)
        self.assertEqual((jobs, [o[2] for o in outcomes]), ([job], ["error", "ok"]))


class WholeWorkdayListTests(unittest.TestCase):
    ENTRY = {"name": "Acme", "host": "acme.wd1.myworkdayjobs.com", "tenant": "acme", "site": "ext"}

    def fetch(self, titles, total=None):
        calls = []

        def post(url, json, timeout):
            calls.append((json["searchText"], json["offset"]))
            rows = titles[json["offset"]:json["offset"] + 20]
            data = {"total": (len(titles) if total is None else total) if json["offset"] == 0 else 0,
                    "jobPostings": [{"title": t, "externalPath": f"/job/x/{t.replace(' ', '-')}_R{json['offset'] + i}"} for i, t in enumerate(rows)]}
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: data)
        with mock.patch.object(sources, "_session", lambda: SimpleNamespace(post=post)):
            return sources.fetch_workday(self.ENTRY, TERMS, 3, 0), calls

    def test_a_small_site_is_read_whole_and_keeps_only_titles_sharing_a_word(self):
        jobs, calls = self.fetch(["Nurse"] * 40 + ["Data Engineer II", "Web Developer"])
        self.assertEqual([j.title for j in jobs], ["Data Engineer II", "Web Developer"])
        self.assertTrue(all(term == "" for term, _ in calls))

    def test_a_big_site_is_searched_word_by_word(self):
        _, calls = self.fetch(["Developer"] * 5, total=5000)
        self.assertEqual([term for term, _ in calls][:1], [""])
        self.assertEqual({term for term, _ in calls[1:]}, set(TERMS))

    def test_an_empty_site_is_one_request(self):
        self.assertEqual(self.fetch([]), ([], [("", 0)]))


if __name__ == "__main__":
    unittest.main()
