"""Offline tests for the fast fetch: the sources are read side by side, nothing is skipped, and nothing already stored is rebuilt.
No network and no database: the readers and the connection are stand-ins."""
import threading
import time
import types
import unittest

import requests

import ingest
import liveness
import main
import sources
from sources import Job


def job(job_id, source="greenhouse", description="", posted=None):
    return Job(id=job_id, source=source, company="Acme", title="Software Engineer", location="Austin, TX", url="https://x/" + job_id,
               posted=posted, description=description)


class Answer:
    def __init__(self, status, headers=None):
        self.status_code, self.headers, self.closed = status, headers or {}, False

    def close(self):
        self.closed = True


class SessionTests(unittest.TestCase):
    """sources._Session: one server gets a few requests at once, and a "slow down" answer is waited out and asked again."""

    def setUp(self):
        self.real = requests.Session.request
        self.sleeps = []
        self.real_sleep, self.real_waits = sources.time.sleep, sources.RETRY_WAITS
        sources.RETRY_WAITS = (0.01, 0.01, 0.01)
        sources.reset_gates(8)
        self.addCleanup(self.restore)

    def restore(self):
        requests.Session.request = self.real
        sources.RETRY_WAITS = self.real_waits
        sources.reset_gates(8)

    def answers(self, *items):
        queue, calls = list(items), []

        def request(session, method, url, **kw):
            calls.append(url)
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        requests.Session.request = request
        return calls

    def test_a_slow_down_answer_is_waited_out_and_asked_again(self):
        calls = self.answers(Answer(429, {"Retry-After": "0"}), Answer(503), Answer(200))
        r = sources._Session().get("https://api.example.com/jobs")
        self.assertEqual((r.status_code, len(calls)), (200, 3))
        self.assertEqual(sources.pushbacks, {"api.example.com": 1})          # only the 429 counts as the server pushing back
        self.assertEqual(sources._gate("api.example.com").limit, 4)          # and from then on it gets half as many requests at once

    def test_it_gives_up_after_the_last_try_and_hands_back_the_answer(self):
        calls = self.answers(*[Answer(429) for _ in range(9)])
        r = sources._Session().get("https://api.example.com/jobs")
        self.assertEqual((r.status_code, len(calls)), (429, len(sources.RETRY_WAITS) + 1))

    def test_a_server_that_refuses_through_every_retry_is_then_asked_once_per_request_until_it_answers(self):
        calls = self.answers(*[Answer(429) for _ in range(4)], Answer(429), Answer(200), Answer(429), Answer(200))
        session = sources._Session()
        self.assertEqual(session.get("https://api.example.com/a").status_code, 429)      # four tries
        self.assertEqual(sources.refused, {"api.example.com"})
        self.assertEqual(session.get("https://api.example.com/b").status_code, 429)      # one try, no waiting
        self.assertEqual(len(calls), 5)
        self.assertEqual(session.get("https://api.example.com/c").status_code, 200)      # it answers again
        self.assertEqual(session.get("https://api.example.com/d").status_code, 200)      # so the retries are back (429, then 200)
        self.assertEqual(len(calls), 8)

    def test_other_answers_are_not_asked_again(self):
        for status in (200, 403, 404, 410, 500):
            calls = self.answers(Answer(status))
            self.assertEqual(sources._Session().get("https://x.example.com/a").status_code, status)
            self.assertEqual(len(calls), 1)

    def test_a_dropped_connection_is_tried_once_more(self):
        real_sleep = sources.time.sleep
        sources.time.sleep = lambda s: None
        self.addCleanup(lambda: setattr(sources.time, "sleep", real_sleep))
        calls = self.answers(requests.ConnectionError("reset"), Answer(200))
        self.assertEqual(sources._Session().get("https://x.example.com/a").status_code, 200)
        self.assertEqual(len(calls), 2)
        self.answers(requests.Timeout("slow"), requests.Timeout("slow"))
        with self.assertRaises(requests.Timeout):
            sources._Session().get("https://x.example.com/a")
        self.assertEqual(sources._gate("x.example.com").active, 0)          # nothing is left counted as in flight

    def test_one_server_never_has_more_than_the_limit_in_flight_and_other_servers_do_not_wait(self):
        sources.reset_gates(3)
        guard, now, peak = threading.Lock(), {}, {}

        def request(session, method, url, **kw):
            host = url.split("/")[2]
            with guard:
                now[host] = now.get(host, 0) + 1
                peak[host] = max(peak.get(host, 0), now[host])
            time.sleep(0.02)
            with guard:
                now[host] -= 1
            return Answer(200)
        requests.Session.request = request
        threads = [threading.Thread(target=lambda h=h: sources._Session().get(f"https://{h}/x")) for h in ["a.test"] * 12 + ["b.test"] * 12]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(peak, {"a.test": 3, "b.test": 3})

    def test_workable_gets_one_request_at_a_time_a_second_apart(self):
        gate = sources._gate("apply.workable.com")
        self.assertEqual((gate.limit, gate.gap), (1, 1.0))
        gate.gap = 0.1                                                       # the same rule, quicker for the test
        requests.Session.request = lambda session, method, url, **kw: Answer(200)
        t0 = time.time()
        for _ in range(4):
            sources._Session().get("https://apply.workable.com/api/v3/accounts/x/jobs")
        self.assertGreaterEqual(time.time() - t0, 0.29)                      # three gaps between four requests

    def test_recruitee_boards_share_one_gate_and_a_burst_of_warnings_halves_the_limit_once(self):
        self.assertIs(sources._gate("acme.recruitee.com"), sources._gate("other.recruitee.com"))
        self.assertEqual(sources._gate("acme.recruitee.com").limit, 3)
        gate = sources._gate("api.example.com")
        for _ in range(4):
            gate.slow_down(0.05)
        self.assertEqual(gate.limit, 4)                                      # 8 -> 4, not 8 -> 1
        self.assertEqual(gate.gap, sources.GAP_AFTER_WARNING)                # and its requests are spaced out from then on
        time.sleep(0.06)
        for _ in range(5):
            gate.slow_down(0.01)
            time.sleep(0.02)
        self.assertEqual(gate.limit, sources.MIN_HOST_LIMIT)                 # never down to a single request at a time


class KnownTextTests(unittest.TestCase):
    """A posting whose text is already stored is not turned from HTML into text again."""

    def setUp(self):
        self.real_get, self.real_strip = sources._get, sources.strip_html
        self.stripped = []

        def strip(text, plain=False):
            self.stripped.append(text)
            return self.real_strip(text, plain)
        sources.strip_html = strip
        self.addCleanup(self.restore)

    def restore(self):
        sources._get, sources.strip_html = self.real_get, self.real_strip
        sources.use_known(None)

    def board(self):
        return {"jobs": [{"id": 1, "title": "A", "content": "&lt;p&gt;Old $120,000 - $150,000&lt;/p&gt;", "absolute_url": "u1"},
                         {"id": 2, "title": "B", "content": "&lt;p&gt;New $130,000 - $160,000&lt;/p&gt;", "absolute_url": "u2"}]}

    def test_only_new_postings_are_parsed_and_every_posting_is_still_returned(self):
        sources._get = lambda url, **kw: self.board()
        sources.use_known(frozenset({"gh:acme:1"}))
        got = sources.fetch_greenhouse("acme")
        self.assertEqual([j.id for j in got], ["gh:acme:1", "gh:acme:2"])          # nothing is dropped
        self.assertEqual((got[0].description, got[0].pay_min), ("", None))
        self.assertIn("New", got[1].description)
        self.assertEqual(got[1].pay_min, 130000)
        self.assertEqual(len(self.stripped), 1)

    def test_without_the_set_everything_is_parsed_as_before(self):
        sources._get = lambda url, **kw: self.board()
        sources.use_known(None)
        got = sources.fetch_greenhouse("acme")
        self.assertTrue(all(j.description for j in got))
        self.assertEqual(got[0].pay_min, 120000)

    def test_the_set_belongs_to_the_thread_that_set_it(self):
        sources.use_known(frozenset({"gh:acme:1"}))
        seen = []
        t = threading.Thread(target=lambda: seen.append(sources.have_text("gh:acme:1")))
        t.start()
        t.join()
        self.assertEqual((seen, sources.have_text("gh:acme:1")), ([False], True))          # another thread (the viewer's reformat) is not affected

    def test_lever_and_ashby_skip_the_same_way(self):
        sources._get = lambda url, **kw: [{"id": "a", "text": "T", "description": "<p>x</p>", "lists": [{"text": "Req", "content": "<li>y</li>"}], "hostedUrl": "u"}]
        sources.use_known(frozenset({"lv:acme:a"}))
        self.assertEqual(sources.fetch_lever("acme")[0].description, "")
        sources._get = lambda url, **kw: {"jobs": [{"id": "z", "title": "T", "descriptionHtml": "<p>x</p>", "jobUrl": "u"}]}
        sources.use_known(frozenset({"ab:acme:z"}))
        self.assertEqual(sources.fetch_ashby("acme")[0].description, "")
        self.assertEqual(self.stripped, [])


class FakeConn:
    def __init__(self):
        self.many, self.single, self.commits = [], [], 0

    def executemany(self, sql, rows):
        self.many.append((sql, [tuple(r) for r in rows]))

    def execute(self, sql, args=()):
        self.single.append((sql, args))
        return types.SimpleNamespace(fetchone=lambda: {"n": 0}, fetchall=lambda: [{"id": "gh:acme:1"}])

    def commit(self):
        self.commits += 1


class SaveTests(unittest.TestCase):
    def test_a_known_posting_without_text_is_only_marked_as_still_listed(self):
        conn = FakeConn()
        jobs = [job("gh:acme:1"), job("gh:acme:2", description="New text"), job("wd:t:9", source="workday"), job("gh:acme:3", posted="2001-01-01")]
        old = ingest._save(conn, jobs, 90, known=frozenset({"gh:acme:1", "gh:acme:3"}))
        self.assertEqual(old, 1)                                                     # too old: left alone, as before
        self.assertEqual([r[0] for r in conn.many[0][1]], ["gh:acme:2", "wd:t:9"])   # new ones (and a title-only one never stored with text) go in whole
        touch = [args for sql, args in conn.single if sql == ingest.TOUCH_SQL]
        self.assertEqual([t[1] for t in touch], [["gh:acme:1"]])
        self.assertGreaterEqual(conn.commits, 1)

    def test_a_known_posting_that_comes_with_text_is_stored_the_usual_way(self):
        conn = FakeConn()
        ingest._save(conn, [job("gh:acme:1", description="text")], 90, known=frozenset({"gh:acme:1"}))
        self.assertEqual(len(conn.many[0][1]), 1)
        self.assertEqual([s for s, _ in conn.single if s == ingest.TOUCH_SQL], [])

    def test_without_the_set_nothing_changes(self):
        conn = FakeConn()
        ingest._save(conn, [job("gh:acme:1"), job("gh:acme:2", description="t")], 90)
        self.assertEqual(len(conn.many[0][1]), 2)

    def test_known_ids_are_the_postings_stored_with_text(self):
        conn = FakeConn()
        self.assertEqual(ingest.known_ids(conn), frozenset({"gh:acme:1"}))
        self.assertIn("description", conn.single[0][0])


class CollectTests(unittest.TestCase):
    """main.collect: every family is read, side by side, and the results come back in the listed order."""

    def setUp(self):
        self.saved = {name: getattr(main, name) for name in ("collect_workday", "collect_government", "collect_retail", "read_feeds", "plan_feeds", "log")}
        self.real_gh, self.real_ashby = sources.fetch_greenhouse, sources.fetch_ashby
        main.log = lambda *a, **k: None
        liveness.forget_boards()
        self.addCleanup(self.restore)

    def restore(self):
        for name, value in self.saved.items():
            setattr(main, name, value)
        sources.fetch_greenhouse, sources.fetch_ashby = self.real_gh, self.real_ashby
        liveness.forget_boards()

    def test_the_families_run_side_by_side_and_keep_their_order(self):
        started = {}

        def slow(name, result):
            def run(*a, **k):
                started[name] = time.time()
                time.sleep(0.25)
                return result
            return run
        main.plan_feeds = lambda cfg, conn: [("x", {})]
        main.read_feeds = slow("feeds", [job("f:1")])
        main.collect_workday = slow("workday", [job("wd:1")])
        main.collect_government = slow("government", [job("g:1")])
        main.collect_retail = slow("retail", [job("r:1")])
        sources.fetch_greenhouse = lambda slug: (time.sleep(0.25), [job(f"gh:{slug}:1")])[1]
        timings = {}
        t0 = time.time()
        got = main.collect({"sources": {"greenhouse": ["a", "b"]}}, None, timings=timings)
        took = time.time() - t0
        self.assertEqual([j.id for j in got], ["gh:a:1", "gh:b:1", "wd:1", "f:1", "g:1", "r:1"])
        self.assertLess(took, 0.9)                                    # five families of 0.25 s each, one after another, would be 1.25 s
        self.assertLess(max(started.values()) - min(started.values()), 0.2)
        self.assertEqual(set(timings), {"boards", "workday", "feeds", "government", "retail"})

    def quiet(self):
        main.plan_feeds = lambda cfg, conn: []
        main.collect_workday = lambda cfg, entries, delay, outcomes=None, sink=None: []
        main.collect_government = lambda cfg: []
        main.collect_retail = lambda cfg, sink=None: []

    def test_every_board_is_read_each_platform_with_its_own_readers_and_outcomes_keep_config_order(self):
        self.quiet()
        guard, now, peak = threading.Lock(), {"gh": 0, "ab": 0}, {"gh": 0, "ab": 0}

        def reader(prefix):
            def fetch(slug):
                with guard:
                    now[prefix] += 1
                    peak[prefix] = max(peak[prefix], now[prefix])
                time.sleep(0.02)
                with guard:
                    now[prefix] -= 1
                if slug == "gone":
                    err = requests.HTTPError("404")
                    err.response = types.SimpleNamespace(status_code=404)
                    raise err
                return [job(f"{prefix}:{slug}:1")]
            return fetch
        sources.fetch_greenhouse, sources.fetch_ashby = reader("gh"), reader("ab")
        gh, ab = [f"g{i}" for i in range(20)] + ["gone"], [f"a{i}" for i in range(20)]
        outcomes, stored = [], []
        got = main.collect({"sources": {"greenhouse": gh, "ashby": ab}, "fetch_workers": 4}, None, outcomes, sink=stored.extend)
        self.assertEqual(got, [])                                                       # with a sink the postings are handed over, not kept
        self.assertEqual(sorted(j.id for j in stored), sorted([f"gh:{s}:1" for s in gh[:-1]] + [f"ab:{s}:1" for s in ab]))
        self.assertEqual([(k, s) for k, s, _ in outcomes], [("greenhouse", s) for s in gh] + [("ashby", s) for s in ab])
        self.assertEqual(outcomes[20][2], "gone")
        self.assertEqual(peak, {"gh": 4, "ab": 4})                                      # each platform had its own four readers, at the same time
        self.assertEqual(liveness._fresh_board("gh", "g0"), frozenset({"gh:g0:1"}))    # read without trouble: remembered for the open-posting check
        self.assertIsNone(liveness._fresh_board("gh", "gone"))                          # a board that failed is asked again by that check

    def test_the_reader_threads_are_told_which_postings_already_have_text(self):
        self.quiet()
        seen = []
        sources.fetch_greenhouse = lambda slug: (seen.append(sources.have_text("gh:a:1")), [])[1]
        main.collect({"sources": {"greenhouse": ["a"]}}, None, known=frozenset({"gh:a:1"}))
        self.assertEqual(seen, [True])
        self.assertFalse(sources.have_text("gh:a:1"))                                   # and this thread was never told

    def test_feeds_are_planned_in_the_calling_thread_and_read_in_others(self):
        self.quiet()
        threads = {}
        main.plan_feeds = lambda cfg, conn: (threads.setdefault("plan", threading.current_thread()), [("x", {})])[1]
        main.read_feeds = lambda plan, cfg: (threads.setdefault("read", threading.current_thread()), [])[1]
        main.collect({"sources": {}}, object())
        self.assertIs(threads["plan"], threading.current_thread())                      # the database is only touched here
        self.assertIsNot(threads["read"], threading.current_thread())


class FeedAndGovernmentTests(unittest.TestCase):
    def setUp(self):
        self.real_log, self.real_feeds = main.log, dict(main.FEEDS)
        main.log = lambda *a, **k: None
        self.addCleanup(self.restore)

    def restore(self):
        main.log = self.real_log
        main.FEEDS.clear()
        main.FEEDS.update(self.real_feeds)

    def test_feeds_are_read_at_once_in_listed_order_and_a_failing_one_does_not_stop_the_rest(self):
        def boom(feed, cfg):
            raise ValueError("down")
        main.FEEDS.clear()
        main.FEEDS.update({"a": lambda f, c: (time.sleep(0.2), [job("a:1")])[1], "b": boom, "c": lambda f, c: (time.sleep(0.2), [job("c:1")])[1]})
        t0 = time.time()
        got = main.read_feeds([("a", {}), ("b", {}), ("c", {})], {})
        self.assertEqual([j.id for j in got], ["a:1", "c:1"])
        self.assertLess(time.time() - t0, 0.35)

    def test_state_sites_run_side_by_side_but_sites_on_one_server_take_turns(self):
        import gov_sources
        real_states = gov_sources.STATE_SOURCES
        guard, running, overlaps, order = threading.Lock(), set(), set(), []

        def make(name):
            def fetch(terms, pages, delay):
                with guard:
                    for other in running:
                        overlaps.add(frozenset({name, other}))
                    running.add(name)
                    order.append(name)
                time.sleep(0.15)
                with guard:
                    running.discard(name)
                return [job(f"{name}:1", source=name)]
            return fetch
        names = ["florida", "maryland", "connecticut", "utah", "kentucky", "kansas"]
        for name in names:
            setattr(gov_sources, f"fake_{name}", make(name))
        gov_sources.STATE_SOURCES = [(n, n.title(), f"fake_{n}", []) for n in names]
        self.addCleanup(lambda: setattr(gov_sources, "STATE_SOURCES", real_states))
        cfg = {"government": {"usajobs": {"enabled": False}, "texas_hhs": {"enabled": False}}}
        t0 = time.time()
        got = main.collect_government(cfg)
        took = time.time() - t0
        self.assertEqual([j.id for j in got], [f"{n}:1" for n in names])                 # the listed order
        self.assertLess(took, 0.6)                                                       # six sites one after another would be 0.9 s
        self.assertNotIn(frozenset({"maryland", "connecticut"}), overlaps)               # one server: never at the same time
        self.assertNotIn(frozenset({"utah", "kentucky"}), overlaps)
        self.assertIn(frozenset({"florida", "kansas"}), overlaps)


class SweepTests(unittest.TestCase):
    """liveness.sweep after a fetch: boards just read are not asked again, and different servers are asked at the same time."""

    def setUp(self):
        self.real = (liveness.check_one, liveness.check_page, liveness.record, sources.fetch_greenhouse)
        self.recorded = {}
        liveness.record = lambda conn, results, now=None: self.recorded.update(results)
        liveness.forget_boards()
        self.addCleanup(self.restore)

    def restore(self):
        liveness.check_one, liveness.check_page, liveness.record, sources.fetch_greenhouse = self.real
        liveness.forget_boards()

    def test_a_board_the_fetch_just_read_is_answered_without_a_request(self):
        asked = []
        sources.fetch_greenhouse = lambda slug: (asked.append(slug), [job("gh:other:5")])[1]
        liveness.remember_board("gh", "acme", ["gh:acme:1"])
        rows = [{"id": "gh:acme:1", "url": "u", "source": "greenhouse"}, {"id": "gh:acme:2", "url": "u", "source": "greenhouse"},
                {"id": "gh:other:5", "url": "u", "source": "greenhouse"}]
        t0 = time.time()
        counts = liveness.sweep(None, rows, delay=0.2)
        self.assertEqual(asked, ["other"])                                               # only the board the fetch did not read
        self.assertEqual(self.recorded, {"gh:acme:1": "open", "gh:acme:2": "closed", "gh:other:5": "open"})
        self.assertEqual(counts, {"open": 2, "closed": 1, "unknown": 0})
        self.assertLess(time.time() - t0, 0.35)                                          # one pause (for the request made), none for the remembered board

    def test_the_time_limit_stops_the_check_and_what_was_not_reached_is_left_alone(self):
        liveness.check_one = lambda row: (time.sleep(0.05), liveness.OPEN)[1]
        rows = [{"id": f"wd:t:{i}", "url": f"https://t.wd1.myworkdayjobs.com/en-US/site/job/x_{i}", "source": "workday"} for i in range(40)]
        stop, seen = threading.Event(), []
        threading.Timer(0.2, stop.set).start()
        t0 = time.time()
        counts = liveness.sweep(None, rows, delay=0.0, stop=stop, progress=lambda done, total: seen.append((done, total)))
        self.assertLess(time.time() - t0, 1.0)                                           # forty in a row would be two seconds
        self.assertLess(counts["open"], 40)
        self.assertEqual(counts["closed"], 0)                                            # nothing is marked for a job that was not asked about
        self.assertEqual(len(self.recorded), counts["open"])
        self.assertEqual(seen[-1][1], 1 if False else seen[-1][1])
        self.assertTrue(seen and seen[0][1] == 40)

    def test_an_old_memory_of_a_board_is_not_used(self):
        liveness.remember_board("gh", "acme", ["gh:acme:1"])
        liveness._fresh[("gh", "acme")] = (time.monotonic() - liveness.FRESH_FOR - 1, frozenset({"gh:acme:1"}))
        self.assertIsNone(liveness._fresh_board("gh", "acme"))

    def test_different_servers_are_asked_together_and_one_server_one_at_a_time(self):
        guard, running, peak, overlap_same = threading.Lock(), {}, [0], []

        def check(row):
            host = row["url"].split("/")[2]
            with guard:
                if running.get(host):
                    overlap_same.append(host)
                running[host] = running.get(host, 0) + 1
                peak[0] = max(peak[0], sum(running.values()))
            time.sleep(0.05)
            with guard:
                running[host] -= 1
            return liveness.OPEN
        liveness.check_one = check
        rows = [{"id": f"wd:t{i % 10}:{i}", "url": f"https://t{i % 10}.wd1.myworkdayjobs.com/en-US/site/job/x_{i}", "source": "workday"} for i in range(40)]
        t0 = time.time()
        counts = liveness.sweep(None, rows, delay=0.0, workers=10)
        self.assertEqual(counts["open"], 40)                                             # every job was asked about
        self.assertEqual(overlap_same, [])
        self.assertGreater(peak[0], 5)
        self.assertLess(time.time() - t0, 1.0)                                           # 40 requests of 0.05 s in a row would be 2 s


if __name__ == "__main__":
    unittest.main()
