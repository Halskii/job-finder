"""Offline tests: the apply agent keeps a copy of every resume and cover letter it tailors, and the recovery script finds the old ones."""
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import apply_agent
import recover_agent_resumes
import tailor
import userdata


class KeepCopyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.work = self.root / "work" / "job1"
        self.work.mkdir(parents=True)
        (self.work / "James_Hall_Risk_Analyst_Allstate_resume.pdf").write_bytes(b"%PDF pdf")
        (self.work / "James_Hall_Risk_Analyst_Allstate_resume.docx").write_bytes(b"docx")
        self.conn = SimpleNamespace(user_id=7)
        self.lines = []
        self.patches = [mock.patch.object(userdata, "BASE", self.root / "users"),
                        mock.patch.object(tailor, "config_value", lambda key, default=None: str(self.root / "kept") if key == "resume_folder" else default)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_pdf_and_word_file_are_copied_under_the_same_name(self):
        got = apply_agent.keep_copy("resume", self.conn, self.work, "James_Hall_Risk_Analyst_Allstate_resume.pdf", self.lines.append)
        self.assertEqual(got, self.root / "kept" / "James_Hall_Risk_Analyst_Allstate_resume.pdf")
        self.assertEqual((self.root / "kept" / "James_Hall_Risk_Analyst_Allstate_resume.pdf").read_bytes(), b"%PDF pdf")
        self.assertEqual((self.root / "kept" / "James_Hall_Risk_Analyst_Allstate_resume.docx").read_bytes(), b"docx")
        self.assertTrue((self.work / "James_Hall_Risk_Analyst_Allstate_resume.pdf").exists())      # the one to upload is untouched
        self.assertIn("Kept a copy", self.lines[0])

    def test_without_a_configured_folder_it_is_the_persons_optimized_resumes(self):
        with mock.patch.object(tailor, "config_value", lambda key, default=None: default):
            got = apply_agent.keep_copy("resume", self.conn, self.work, "James_Hall_Risk_Analyst_Allstate_resume.pdf", self.lines.append)
        self.assertEqual(got.parent, self.root / "users" / "7" / "Optimized Resumes")

    def test_a_failure_never_raises(self):
        got = apply_agent.keep_copy("resume", SimpleNamespace(user_id=None), self.work, "x_resume.pdf", self.lines.append)
        self.assertIsNone(got)
        self.assertIn("Could not keep a copy", self.lines[0])


class RecoverTests(unittest.TestCase):
    def test_found_lists_only_tailored_documents_newest_first(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for job, name, age in (("a", "J_H_Role_A_resume.pdf", 300), ("a", "J_H_Role_A_resume.docx", 300), ("b", "J_H_Role_B_cover_letter.pdf", 100),
                                   ("b", "notes.txt", 100), ("c", "Resume.pdf", 50)):
                (root / job).mkdir(exist_ok=True)
                f = root / job / name
                f.write_bytes(b"x")
                t = time.time() - age
                import os
                os.utime(f, (t, t))
            names = [p.name for p in recover_agent_resumes.found(root)]
            self.assertEqual(names[0], "J_H_Role_B_cover_letter.pdf")
            self.assertEqual(set(names), {"J_H_Role_A_resume.pdf", "J_H_Role_A_resume.docx", "J_H_Role_B_cover_letter.pdf"})


if __name__ == "__main__":
    unittest.main()
