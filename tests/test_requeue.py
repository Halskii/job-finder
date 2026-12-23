import unittest

import requeue_workday_logins as R

LOGIN = "Apply agent 2026-12-05 19:37: needs login. State Street's Workday site requires an account."


class WantedTests(unittest.TestCase):
    def test_only_workday_jobs_flagged_for_a_login_are_picked(self):
        state = {
            "wd:statestreet:R1": {"outcome": "flagged", "note": LOGIN, "url": "https://statestreet.wd1.myworkdayjobs.com/x/job/R1"},
            "wd:pnc:R2": {"outcome": "flagged", "note": "Apply agent 2026-12-05 19:37: needs answers. Autopilot did not submit it.", "url": ""},
            "wd:bah:R3": {"outcome": "applied", "note": LOGIN, "url": ""},
            "gh:x:4": {"outcome": "flagged", "note": LOGIN, "url": "https://boards.greenhouse.io/x/jobs/4"},
            "oracle:5": {"outcome": "flagged", "note": LOGIN, "url": "https://acme.myworkdayjobs.com/en-US/site/job/5"},
            "hm:6": {"outcome": "passed", "note": "skipped by you", "url": ""},
            "wd:x:7": {"outcome": "flagged", "note": "Parked 2026-12-04: the title no longer matches", "url": ""},
        }
        self.assertEqual(sorted(R.wanted(state)), ["oracle:5", "wd:statestreet:R1"])

    def test_an_empty_state_gives_nothing(self):
        self.assertEqual(R.wanted({}), [])


if __name__ == "__main__":
    unittest.main()
