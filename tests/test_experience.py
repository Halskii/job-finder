"""Offline tests for the experience sheet (experience.yaml) and how scoring reads it."""
import json
import tempfile
import unittest
from pathlib import Path

import yaml

import experience
import scorer

JOB = {"company": "Acme", "title": "Engineer", "location": "Austin, TX", "posted": None, "pay_min": None, "pay_max": None, "description": "Kubernetes required."}


class SheetTests(unittest.TestCase):
    def home(self, text=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        if text is not None:
            Path(tmp.name, experience.FILE).write_text(text, encoding="utf-8")
        return Path(tmp.name)

    def test_the_blank_sheet_parses_and_every_name_reads_back_as_written(self):
        data = yaml.safe_load(experience.template())
        names = [item for items in experience.SKILLS.values() for item in items]
        self.assertEqual([k for section in data["skills"].values() for k in section], names)      # C#, .NET, names with slashes and brackets
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(list(data["requirements"]), [k for k, _ in experience.REQUIREMENTS])
        self.assertTrue(all(v is None for section in data["skills"].values() for v in section.values()))

    def test_what_each_mark_means(self):
        cases = {3: ("years", 3.0), 0.5: ("years", 0.5), "2 years": ("years", 2.0), "3+": ("years", 3.0), True: ("yes", None), "yes": ("yes", None),
                 "some": ("some", None), "Familiar": ("some", None), False: ("no", None), "no": ("no", None), 0: ("no", None), "never": ("no", None),
                 "used it in a hackathon": ("text", "used it in a hackathon")}
        for value, expected in cases.items():
            self.assertEqual(experience.mark(value), expected, value)
        for blank in (None, "", "   "):
            self.assertIsNone(experience.mark(blank))

    def test_only_answered_lines_reach_scoring(self):
        home = self.home('skills:\n  Languages:\n    Java: 3\n    Go: no\n    Rust:\n    "C#": some\n  Cloud:\n    AWS: yes\n    Azure: 2.5\n  Loose line: 1\n'
                         'requirements:\n  security_clearance_held: none\n  us_citizen: yes\n  willing_to_take_polygraph:\n  certifications_held: [AZ-900]\nnotes: "Available now"\n')
        self.assertEqual(experience.summary(home), {
            "years_used_at_work": {"Java": 3, "Azure": 2.5, "Loose line": 1}, "used_at_work_years_not_given": ["AWS"], "some_exposure_only": ["C#"],
            "no_experience": ["Go"], "requirements": {"security_clearance_held": "none", "us_citizen": "yes", "certifications_held": ["AZ-900"]},
            "notes": "Available now"})
        self.assertEqual(experience.counts(home), {"answered": 6, "blank": 1, "requirements": 3})

    def test_the_profile_is_copied_not_changed_and_no_sheet_means_no_change(self):
        profile = {"name": "J", "strong_skills": ["Java"]}
        self.assertIs(experience.attach(profile, self.home()), profile)                           # no sheet
        self.assertIs(experience.attach(profile, self.home("skills:\n  Languages:\n    Java:\n")), profile)   # nothing answered
        got = experience.attach(profile, self.home("skills:\n  Languages:\n    Java: 3\n"))
        self.assertEqual(got["experience_sheet"], {"years_used_at_work": {"Java": 3}})
        self.assertNotIn("experience_sheet", profile)

    def test_a_broken_sheet_never_stops_scoring_and_is_explained(self):
        home = self.home("skills:\n  Languages:\n   Java: 3\n  Python: [oops\n")
        self.assertEqual(experience.load(home), {})
        self.assertIsNone(experience.summary(home))
        self.assertIn("formatting mistake", experience.problem(home))
        self.assertIsNone(experience.problem(self.home()))
        self.assertIsNone(experience.problem(self.home(experience.template())))

    def test_a_filled_in_template_keeps_the_answers_and_puts_unlisted_skills_under_other(self):
        text = experience.template({"Java": 3, "C#": "some", "Go": "no", "AWS": "yes", "COBOL": 1}, {"us_citizen": True, "certifications_held": ["AZ-900"]}, notes='He said "hi"')
        home = self.home(text)
        sheet = experience.summary(home)
        self.assertEqual(sheet["years_used_at_work"], {"Java": 3, "COBOL": 1})
        self.assertEqual((sheet["some_exposure_only"], sheet["no_experience"], sheet["used_at_work_years_not_given"]), (["C#"], ["Go"], ["AWS"]))
        self.assertEqual(sheet["requirements"], {"us_citizen": "yes", "certifications_held": ["AZ-900"]})
        self.assertIn("COBOL", yaml.safe_load(text)["skills"]["Other"])

    def test_make_writes_a_blank_sheet_once_and_never_overwrites(self):
        home = self.home()
        target = experience.make(home)
        self.assertTrue(target.exists())
        target.write_text("skills:\n  Languages:\n    Java: 9\n", encoding="utf-8")
        experience.make(home)
        self.assertEqual(experience.summary(home), {"years_used_at_work": {"Java": 9}})


class ScoringTests(unittest.TestCase):
    def test_the_sheet_travels_with_the_profile_into_the_scoring_request(self):
        profile = {"name": "J", "experience_sheet": {"years_used_at_work": {"Kubernetes": 1}, "no_experience": ["Go"], "requirements": {"security_clearance_held": "none"}}}
        kw = scorer.build_request("claude-opus-5-5", profile, JOB, 80000)
        text = scorer.request_text(kw)
        self.assertIn('"experience_sheet"', text)
        self.assertIn('"Kubernetes": 1', text)
        self.assertIn("security_clearance_held", text)
        self.assertEqual(kw["model"], "claude-opus-5-5")
        self.assertIn("output_config", kw)                                    # Opus 5.5 thinks first, like the other Claude 5 models

    def test_the_rules_tell_the_model_how_to_read_the_sheet(self):
        for phrase in ("experience_sheet", "final word", "no_experience", "do not round up", "some_exposure_only", "requirements"):
            self.assertIn(phrase, scorer.SYSTEM)

    def test_without_a_sheet_the_request_is_what_it_always_was(self):
        text = scorer.request_text(scorer.build_request("claude-opus-5-5", {"name": "J"}, JOB, 80000))
        self.assertNotIn("experience_sheet", text)
        self.assertTrue(text.startswith("CANDIDATE PROFILE (verified):\n" + json.dumps({"name": "J"}, indent=1)))


if __name__ == "__main__":
    unittest.main()
