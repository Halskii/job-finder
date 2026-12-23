"""Search profiles: one sign-in, several searches, each with its own resume, titles, scores and tracker (profiles.py)."""
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import db
import profiles
import userdata
import web
from errors import UserError
from tests import pgtest, webtest


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._base = mock.patch.object(userdata, "BASE", Path(self.tmp.name) / "users")
        self._base.start()
        self.conn = pgtest.connect()
        self.me = self.conn.user_id

    def tearDown(self):
        self._base.stop()
        self.tmp.cleanup()

    def test_an_account_starts_with_only_its_main_search(self):
        self.assertEqual(profiles.list_profiles(self.conn, self.me), [{"id": self.me, "main": True, "name": "Main"}])

    def test_a_new_profile_is_empty_hidden_and_listed_after_the_main_search(self):
        made = profiles.create(self.conn, self.me, "  Finance ")
        self.assertEqual(made["name"], "Finance")
        self.assertEqual([p["name"] for p in profiles.list_profiles(self.conn, self.me)], ["Main", "Finance"])
        self.assertFalse(userdata.is_set_up(made["id"]))          # no resume, no titles: it starts on the profile page
        row = self.conn.execute("SELECT email, password_hash, owner_id FROM users WHERE id = ?", (made["id"],)).fetchone()
        self.assertTrue(row["email"].endswith("@profiles.invalid"))
        self.assertIsNone(row["password_hash"])                    # nobody can sign in as a profile
        self.assertEqual(row["owner_id"], self.me)

    def test_names_must_be_new_and_not_blank_and_the_number_is_limited(self):
        profiles.create(self.conn, self.me, "Finance")
        for bad in ("finance", "", "   ", "Main"):
            with self.assertRaises(UserError):
                profiles.create(self.conn, self.me, bad)
        for i in range(profiles.MAX_PROFILES - 2):
            profiles.create(self.conn, self.me, f"P{i}")
        with self.assertRaises(UserError):
            profiles.create(self.conn, self.me, "One too many")

    def test_a_profile_cannot_own_profiles(self):
        made = profiles.create(self.conn, self.me, "Finance")
        with self.assertRaises(UserError):
            profiles.create(self.conn, made["id"], "Nested")

    def test_profiles_keep_their_own_titles_resume_and_jobs(self):
        made = profiles.create(self.conn, self.me, "Finance")
        userdata.save_settings(self.me, {**userdata.SETTINGS_DEFAULTS, "titles": ["Software Engineer"]})
        userdata.save_settings(made["id"], {**userdata.SETTINGS_DEFAULTS, "titles": ["Financial Analyst"]})
        self.assertEqual(userdata.load_settings(self.me)["titles"], ["Software Engineer"])
        self.assertEqual(userdata.load_settings(made["id"])["titles"], ["Financial Analyst"])
        userdata.save_resume_text(made["id"], "Financial analyst with five years of modelling, reporting and budgeting experience at a bank. " * 2)
        self.assertIsNone(userdata.resume_kind(self.me))
        self.assertEqual(userdata.resume_kind(made["id"]), "text")
        # jobs are kept per account: a job saved in one profile is not in the other
        other = pgtest.connect(self.conn.schema, user=made["id"])
        other.execute("INSERT INTO postings (id, source, company, title, url, fetched_at, last_seen) VALUES ('p1', 's', 'Co', 'Analyst', 'u', 0, 0)")
        other.execute("INSERT INTO user_jobs (user_id, job_id, first_seen) VALUES (?, 'p1', 0)", (made["id"],))
        other.commit()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM user_jobs").fetchone()["n"], 0)
        self.assertEqual(other.execute("SELECT COUNT(*) AS n FROM user_jobs").fetchone()["n"], 1)

    def test_one_account_cannot_reach_another_accounts_profile(self):
        made = profiles.create(self.conn, self.me, "Finance")
        stranger = pgtest.connect(self.conn.schema, user="stranger@example.com").user_id
        self.assertIsNone(profiles.resolve(self.conn, stranger, str(made["id"])))
        self.assertEqual(profiles.active(self.conn, stranger, made["id"])["id"], stranger)
        with self.assertRaises(UserError):
            profiles.rename(self.conn, stranger, made["id"], "Mine now")
        with self.assertRaises(UserError):
            profiles.delete(self.conn, stranger, made["id"])

    def test_resolve_takes_a_name_or_a_number(self):
        made = profiles.create(self.conn, self.me, "Finance")
        self.assertEqual(profiles.resolve(self.conn, self.me, "finance"), made["id"])
        self.assertEqual(profiles.resolve(self.conn, self.me, str(made["id"])), made["id"])
        self.assertEqual(profiles.resolve(self.conn, self.me, "Main"), self.me)
        self.assertIsNone(profiles.resolve(self.conn, self.me, "Aviation"))

    def test_rename_and_delete(self):
        made = profiles.create(self.conn, self.me, "Finance")
        self.assertEqual(profiles.rename(self.conn, self.me, self.me, "Software")["name"], "Software")   # the main search can be renamed
        profiles.rename(self.conn, self.me, made["id"], "Banking")
        self.assertEqual([p["name"] for p in profiles.list_profiles(self.conn, self.me)], ["Software", "Banking"])
        with self.assertRaises(UserError):
            profiles.delete(self.conn, self.me, self.me)             # the main search cannot be deleted this way
        profiles.delete(self.conn, self.me, made["id"])
        self.assertEqual([p["name"] for p in profiles.list_profiles(self.conn, self.me)], ["Software"])
        self.assertFalse((userdata.BASE / str(made["id"])).exists())

    def test_deleting_an_account_takes_its_profiles_with_it(self):
        made = profiles.create(self.conn, self.me, "Finance")
        self.conn.execute("DELETE FROM users WHERE id = ?", (self.me,))
        self.conn.commit()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM users WHERE id = ?", (made["id"],)).fetchone()["n"], 0)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.site = webtest.Site(cls.tmp.name)
        cls.base = cls.site.base

    @classmethod
    def tearDownClass(cls):
        cls.site.stop()
        cls.tmp.cleanup()

    def call(self, method, path, body=None, token=None, profile=None):
        """(status, headers, parsed body) of one request as the signed-in user, on a profile if one is named."""
        cookies = [f"{web.COOKIE}={token or self.site.token}"] + ([f"{web.PROFILE_COOKIE}={profile}"] if profile else [])
        req = urllib.request.Request(self.base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Cookie": "; ".join(cookies)})
        try:
            r = urllib.request.build_opener(NoRedirect).open(req)
            status, head, raw = r.status, r.headers, r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            status, head, raw = e.code, e.headers, e.read().decode("utf-8")
        try:
            return status, head, json.loads(raw)
        except ValueError:
            return status, head, raw

    def test_make_a_profile_switch_to_it_and_back(self):
        status, head, body = self.call("POST", "/api/profiles", {"name": "Aviation"})
        self.assertEqual(status, 200)
        pid = body["profile"]["id"]
        self.assertIn(f"{web.PROFILE_COOKIE}={pid}", head["Set-Cookie"])        # the page is now on the new profile
        _, _, me = self.call("GET", "/api/me", profile=pid)
        self.assertEqual((me["id"], me["account_id"], me["profile"], me["main"]), (pid, self.site.uid, "Aviation", False))
        _, _, d = self.call("GET", "/api/profile", profile=pid)
        self.assertFalse(d["set_up"])                                            # empty: resume and titles still to add
        self.assertEqual(d["settings"]["titles"], [])
        _, _, mine = self.call("GET", "/api/profile")                            # without the cookie it is the main search
        self.assertTrue(mine["set_up"])
        self.assertEqual(mine["settings"]["titles"], ["Software Engineer"])
        status, head, _ = self.call("POST", "/api/profiles/switch", {"id": self.site.uid})
        self.assertEqual(status, 200)
        self.assertIn(f"{web.PROFILE_COOKIE}=", head["Set-Cookie"])               # cookie cleared: back on the main search
        _, _, listing = self.call("GET", "/api/profiles", profile=pid)
        self.assertEqual({p["name"]: p["active"] for p in listing["profiles"]}["Aviation"], True)
        self.assertFalse(listing["profiles"][0]["active"])                       # the main search comes first, and is not the active one

    def test_the_new_profile_has_its_own_resume_and_titles(self):
        _, _, body = self.call("POST", "/api/profiles", {"name": "Banking"})
        pid = body["profile"]["id"]
        status, _, _ = self.call("POST", "/api/resume-text", {"text": "Credit analyst with several years of underwriting and portfolio review at a regional bank. " * 3}, profile=pid)
        self.assertEqual(status, 200)
        self.assertEqual(userdata.resume_kind(pid), "text")
        self.assertIsNone(userdata.resume_kind(self.site.uid))
        status, _, _ = self.call("POST", "/api/profile/save", {"settings": {"titles": ["Credit Analyst"]}, "profile": {"name": "Test"}}, profile=pid)
        self.assertEqual(status, 200)
        self.assertEqual(userdata.load_settings(pid)["titles"], ["Credit Analyst"])
        self.assertEqual(userdata.load_settings(self.site.uid)["titles"], ["Software Engineer"])

    def test_a_cookie_for_someone_elses_profile_is_ignored(self):
        _, other_token = self.site.new_user("second@example.com")
        _, _, body = self.call("POST", "/api/profiles", {"name": "Mine"}, token=other_token)
        theirs = body["profile"]["id"]
        _, _, me = self.call("GET", "/api/me", profile=theirs)                  # my session with their profile's number
        self.assertEqual(me["id"], self.site.uid)
        status, _, _ = self.call("POST", "/api/profiles/switch", {"id": theirs})
        self.assertEqual(status, 404)
        status, _, _ = self.call("POST", "/api/profiles/delete", {"id": theirs})
        self.assertEqual(status, 422)
        status, _, _ = self.call("POST", "/api/profiles/rename", {"id": theirs, "name": "Hijacked"})
        self.assertEqual(status, 422)

    def test_bad_requests_are_refused(self):
        self.assertEqual(self.call("POST", "/api/profiles", {"name": ""})[0], 422)
        self.assertEqual(self.call("POST", "/api/profiles/switch", {"id": "1"})[0], 400)
        self.assertEqual(self.call("POST", "/api/profiles/switch", {})[0], 400)
        self.assertEqual(self.call("POST", "/api/profiles/delete", {"id": True})[0], 400)
        req = urllib.request.Request(self.base + "/api/profiles", method="GET")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 401)                                # signed out: no profiles either

    def test_deleting_the_active_profile_goes_back_to_the_main_search(self):
        _, _, body = self.call("POST", "/api/profiles", {"name": "Temp"})
        pid = body["profile"]["id"]
        status, head, _ = self.call("POST", "/api/profiles/delete", {"id": pid}, profile=pid)
        self.assertEqual(status, 200)
        self.assertIn(f"{web.PROFILE_COOKIE}=", head["Set-Cookie"])
        _, _, me = self.call("GET", "/api/me", profile=pid)                      # the old cookie now points at nothing
        self.assertEqual(me["id"], self.site.uid)


if __name__ == "__main__":
    unittest.main()
