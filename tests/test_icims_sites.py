"""The iCIMS career portals in retail_sitemap.SITES. The addresses below are ones the portals' own sitemaps list (checked November 2026)."""
import unittest
from datetime import date

import retail_sitemap as rsm
import retail_sources
import sources

PORTALS = {"gdms": "careers-gdms.icims.com", "mercuryinsurance": "careers-mercuryinsurance.icims.com", "amtrust": "careers-amtrustgroup.icims.com",
           "oldnational": "careers-oldnational.icims.com", "primehealthcare": "careers-primehealthcare.icims.com", "cooperhealth": "careers-cooperhealth.icims.com",
           "commonspirit": "careers-commonspirit.icims.com", "ibex": "uscareers-ibex.icims.com", "canon": "external-canoncareers.icims.com", "urbn": "homeoffice-na-urbn.icims.com",
           "eastwestbank": "careers-eastwestbank.icims.com", "stifel": "careers-stifel.icims.com", "fulton": "careers-fult.icims.com", "ucbi": "careers-ucbi.icims.com", "wafd": "careers-wafd.icims.com", "msci": "uscareers-msci.icims.com", "uwm": "careers-uwmcareers.icims.com", "libertymutual": "careers-libertymutual.icims.com", "berkley": "careers-berkley.icims.com", "alaskaair": "corporatejobs-alaskaair.icims.com", "envoyair": "us-envoyair.icims.com", "endeavorair": "careers-endeavorair.icims.com", "psaairlines": "careers-psaairlines.icims.com", "jobyaviation": "careers-jobyaviation.icims.com", "peraton": "careers-peraton.icims.com"}
TODAY = date(2026, 11, 25)


def entries(host):
    return [(f"https://{host}/jobs/intro", ""), (f"https://{host}/jobs/search", ""),
            (f"https://{host}/jobs/74624/test-engineer-%28cleared%29/job", "2026-11-20"),
            (f"https://{host}/jobs/20373/application-developer-iii/job", "2026-11-18"),
            (f"https://{host}/jobs/6753/software-engineer-ii/job", "2026-11-10"),
            (f"https://{host}/jobs/23686/director%2c-claims-regulatory-compliance-%26-governance/job", "2026-11-01"),
            (f"https://{host}/jobs/555/candidate-sourcing-software-engineer/job", "2026-11-22"),        # a title that puts the address on a blocked path
            (f"https://{host}/jobs/556/software-engineer-login-services/job", "2026-11-22")]


class SiteTests(unittest.TestCase):
    def test_each_portal_is_read_from_its_sitemap_and_the_job_pages_are_the_frameless_ones(self):
        for key, host in PORTALS.items():
            site = rsm.SITES[key]
            self.assertEqual(site.sitemaps, (f"https://{host}/sitemap.xml",), key)
            self.assertEqual(site.suffix, "?in_iframe=1", key)

    def test_a_search_word_picks_the_job_addresses_and_only_those(self):
        for key, host in PORTALS.items():
            got = rsm.parse_sitemap(rsm.SITES[key], entries(host), ["software engineer", "application developer", "test engineer"], key, today=TODAY)
            self.assertEqual(sorted(j.id for j in got), sorted(f"{key}:{i}" for i in (74624, 20373, 6753)), key)
            self.assertTrue(all(j.detail["api"] == j.url + "?in_iframe=1" for j in got))      # the page is read without the frame; the link stays plain
            self.assertEqual({j.company for j in got} - {rsm.SITES[key].label}, {"Urban Outfitters", "Anthropologie", "Free People", "Nuuly", "Terrain"} & {j.company for j in got})

    def test_an_address_robots_txt_blocks_is_not_listed(self):
        for key, host in PORTALS.items():
            ids = {j.id for j in rsm.parse_sitemap(rsm.SITES[key], entries(host), ["software engineer", "candidate", "login"], key, today=TODAY)}
            self.assertNotIn(f"{key}:555", ids, key)           # /jobs/*candidate
            self.assertNotIn(f"{key}:556", ids, key)           # /jobs/*login
            self.assertIn(f"{key}:6753", ids, key)

    def test_the_avoid_rule_matches_what_the_robots_txt_says(self):
        import re
        blocked = ["/jobs/referral", "/jobs/12/refer-a-friend-referral-bonus/job", "/jobs/login", "/jobs/9/login-engineer/job", "/jobs/candidate",
                   "/jobs/9/candidate-experience-lead/job", "/jobs/reminder"]
        allowed = ["/jobs/search", "/jobs/1/software-engineer/job", "/jobs/2/reminders-app-developer/job".replace("reminders", "alerts")]
        for path in blocked:
            self.assertTrue(re.search(rsm._ICIMS_AVOID, path), path)
        for path in allowed:
            self.assertFalse(re.search(rsm._ICIMS_AVOID, path), path)

    def test_every_portal_is_a_retailer_source_with_a_page_reader(self):
        keys = {k for k, *_ in retail_sources.RETAIL_SOURCES}
        for key in PORTALS:
            self.assertIn(key, keys)
            self.assertIs(sources.DETAIL_FILLERS[key], rsm.fill_sitemap_detail)


if __name__ == "__main__":
    unittest.main()
