"""robotsrules.py: the robots.txt reader the page checks use. It must understand the `*` and `$` wildcards that Python's own parser ignores."""
import unittest

import robotsrules

ICIMS = """User-agent: *
Sitemap: https://careers-example.icims.com/sitemap.xml
Disallow: /jobs/*referral
Disallow: /jobs/referral
Disallow: /jobs/*login
Disallow: /jobs/login
Disallow: /jobs/*candidate
Disallow: /jobs/candidate
Disallow: /jobs/reminder
Disallow: /connect
Disallow: /connect/*interest
Disallow: /connect/interest
Disallow: /connect/*resume
Disallow: /connect/resume
"""


class RobotsTests(unittest.TestCase):
    def test_wildcards_and_the_longest_rule(self):
        r = robotsrules.Robots()
        r.parse(ICIMS.splitlines() + ["Allow: /connect/public", "Disallow: /*.pdf$", "Crawl-delay: 3"])
        ok = lambda path: r.can_fetch("job-finder", f"https://careers-example.icims.com{path}")
        self.assertTrue(ok("/jobs/search?ss=1&searchKeyword=software+engineer&in_iframe=1"))
        self.assertTrue(ok("/jobs/123/software-engineer/job"))
        self.assertFalse(ok("/jobs/123/candidate-experience-engineer/job"))      # `Disallow: /jobs/*candidate`
        self.assertFalse(ok("/jobs/login"))
        self.assertFalse(ok("/connect/anything"))
        self.assertTrue(ok("/connect/public"))                                   # the longer Allow wins
        self.assertFalse(ok("/files/a.pdf"))
        self.assertTrue(ok("/files/a.pdf?x=1"))                                  # `$` means the address ends there
        self.assertEqual(r.crawl_delay("job-finder"), 3.0)

    def test_a_group_naming_the_agent_beats_the_group_for_everyone(self):
        r = robotsrules.Robots()
        r.parse("User-agent: job-finder\nDisallow: /\n\nUser-agent: *\nAllow: /\n".splitlines())
        self.assertFalse(r.can_fetch("job-finder/0.1", "https://x/a"))
        self.assertTrue(r.can_fetch("other", "https://x/a"))
        r.parse("User-agent: a\nUser-agent: b\nDisallow: /x\n\nUser-agent: *\nDisallow:\n".splitlines())
        self.assertFalse(r.can_fetch("b", "https://x/x"))
        self.assertTrue(r.can_fetch("c", "https://x/x"))

    def test_no_file_and_an_empty_disallow_block_nothing(self):
        r = robotsrules.Robots()
        r.parse([])
        self.assertTrue(r.can_fetch("job-finder", "https://x/a"))
        self.assertIsNone(r.crawl_delay("job-finder"))
        r.parse(["User-agent: *", "Disallow:"])
        self.assertTrue(r.can_fetch("job-finder", "https://x/a"))

    def test_comments_and_unknown_lines_are_ignored(self):
        r = robotsrules.Robots()
        r.parse(["# a comment", "User-agent: * # everyone", "Disallow: /private # keep out", "Content-Signal: search=yes", "garbage"])
        self.assertFalse(r.can_fetch("job-finder", "https://x/private/a"))
        self.assertTrue(r.can_fetch("job-finder", "https://x/public"))


if __name__ == "__main__":
    unittest.main()
