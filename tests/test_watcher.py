import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import watcher  # noqa: E402

CONFIG = {"min_floor": 52, "max_floor": None, "units": []}


def feed(*numbers):
    """A feed shaped like SightMap's, with one unit per number given."""
    floors, units = {}, []
    for n in numbers:
        fl = int(n[:-2])
        floors[fl] = {"id": f"f{fl}", "filter_short_label": str(fl)}
        units.append({"unit_number": n, "floor_id": f"f{fl}", "floor_plan_id": "p1",
                      "area": 700, "price": 3500, "available_on": "2027-01-06",
                      "display_available_on": "Available Jan 6th"})
    return {"data": {"units": units, "floors": list(floors.values()),
                     "floor_plans": [{"id": "p1", "filter_label": "A1",
                                      "bedroom_label": "1 Bed", "bathroom_label": "1 Bath"}]}}


class Recorder:
    def __init__(self, ok=True):
        self.sent, self.ok = [], ok

    def __call__(self, msg):
        self.sent.append(msg)
        return self.ok


def check(state, numbers, send, config=CONFIG):
    watcher.apply_success(state, watcher.parse_units(feed(*numbers)), config, send, "now")


class ParseTests(unittest.TestCase):
    def test_floor_comes_from_the_feed(self):
        units = watcher.parse_units(feed("5702", "504"))
        self.assertEqual(units["5702"]["floor"], 57)
        self.assertEqual(units["504"]["floor"], 5)

    def test_floor_falls_back_to_the_unit_number(self):
        f = feed("5702")
        f["data"]["floors"] = []
        self.assertEqual(watcher.parse_units(f)["5702"]["floor"], 57)

    def test_bad_shapes_are_failures(self):
        empty = feed("5702")
        empty["data"]["units"] = []
        no_units = feed("5702")
        del no_units["data"]["units"]
        for bad in ({}, {"data": []}, empty, no_units, [1]):
            with self.assertRaises(watcher.FeedError):
                watcher.parse_units(bad)

    def test_feed_address_is_found_in_the_embed_page(self):
        html = ('window.__APP_CONFIG__ = {"sightmaps":[{"href":'
                '"https:\\/\\/sightmap.com\\/app\\/api\\/v1\\/abc123\\/sightmaps\\/62120"}]}')
        self.assertEqual(watcher.discover_feed_url(html),
                         "https://sightmap.com/app/api/v1/abc123/sightmaps/62120")
        with self.assertRaises(watcher.FeedError):
            watcher.discover_feed_url("<html></html>")


class MatchTests(unittest.TestCase):
    def unit(self, number):
        return watcher.parse_units(feed(number))[number]

    def test_floor_52_and_up(self):
        self.assertTrue(watcher.matches(self.unit("5201"), CONFIG))
        self.assertTrue(watcher.matches(self.unit("5702"), CONFIG))
        self.assertFalse(watcher.matches(self.unit("5109"), CONFIG))
        self.assertFalse(watcher.matches(self.unit("504"), CONFIG))

    def test_named_units_and_ranges(self):
        cfg = {"min_floor": None, "max_floor": None, "units": ["504"]}
        self.assertTrue(watcher.matches(self.unit("504"), cfg))
        self.assertFalse(watcher.matches(self.unit("5702"), cfg))
        cfg = {"min_floor": 40, "max_floor": 45, "units": []}
        self.assertTrue(watcher.matches(self.unit("4504"), cfg))
        self.assertFalse(watcher.matches(self.unit("4601"), cfg))


class FlowTests(unittest.TestCase):
    def test_first_check_sends_one_summary(self):
        state, send = watcher.new_state(), Recorder()
        check(state, ["5702", "5309", "504"], send)
        self.assertEqual(len(send.sent), 1)
        self.assertIn("5702", send.sent[0]["message"])
        self.assertNotIn("504:", send.sent[0]["message"])
        self.assertEqual(sorted(state["known"]), ["5309", "5702"])

    def test_new_opening_alerts_once(self):
        state = watcher.new_state()
        check(state, ["5702"], Recorder())
        send = Recorder()
        check(state, ["5702", "5405", "1208"], send)
        self.assertEqual([m["title"] for m in send.sent],
                         ["Wolf Point East: unit 5405 is available"])
        check(state, ["5702", "5405"], send)
        self.assertEqual(len(send.sent), 1)

    def test_relisted_unit_alerts_again(self):
        state, send = watcher.new_state(), Recorder()
        check(state, ["5702", "1208"], send)
        for _ in range(watcher.FORGET_AFTER_MISSES):
            check(state, ["1208"], send)
        self.assertEqual(state["known"], {})
        check(state, ["5702", "1208"], send)
        self.assertEqual(len(send.sent), 2)
        self.assertIn("5702", send.sent[1]["title"])

    def test_brief_absence_does_not_alert_twice(self):
        state, send = watcher.new_state(), Recorder()
        check(state, ["5702", "1208"], send)
        check(state, ["1208"], send)
        check(state, ["1208"], send)
        check(state, ["5702", "1208"], send)
        self.assertEqual(len(send.sent), 1)
        self.assertNotIn("missing", state["known"]["5702"])
        # the miss count restarts after the unit came back
        check(state, ["1208"], send)
        check(state, ["1208"], send)
        self.assertIn("5702", state["known"])

    def test_failed_push_is_retried(self):
        state = watcher.new_state()
        check(state, ["1208"], Recorder())
        check(state, ["5702", "1208"], Recorder(ok=False))
        self.assertNotIn("5702", state["known"])
        send = Recorder()
        check(state, ["5702", "1208"], send)
        self.assertEqual(len(send.sent), 1)

    def test_failed_summary_is_retried(self):
        state = watcher.new_state()
        check(state, ["5702"], Recorder(ok=False))
        self.assertFalse(state["initialized"])
        send = Recorder()
        check(state, ["5702"], send)
        self.assertTrue(state["initialized"])
        self.assertIn("started", send.sent[0]["title"])

    def test_broken_alert_once_then_recovery(self):
        state, send = watcher.new_state(), Recorder()
        check(state, ["5702"], send)
        before = copy.deepcopy(state["known"])
        for _ in range(5):
            watcher.apply_failure(state, watcher.FeedError("boom"), send)
        broken = [m for m in send.sent if "not working" in m["title"]]
        self.assertEqual(len(broken), 1)
        self.assertEqual(state["known"], before)
        check(state, ["5702"], send)
        self.assertIn("working again", send.sent[-1]["title"])
        self.assertEqual(state["failures"], 0)
        self.assertFalse(state["broken_alerted"])

    def test_two_failures_stay_quiet(self):
        state, send = watcher.new_state(), Recorder()
        watcher.apply_failure(state, "x", send)
        watcher.apply_failure(state, "x", send)
        self.assertEqual(send.sent, [])


class RunTests(unittest.TestCase):
    """run() end to end on files, in dry-run mode (no topic, no network)."""

    def setUp(self):
        import json, tempfile
        self.json = json
        self.dir = tempfile.mkdtemp()
        self.state = os.path.join(self.dir, "state.json")
        self.config = os.path.join(self.dir, "config.json")
        self.feed = os.path.join(self.dir, "feed.json")
        self.write(self.config, CONFIG)

    def write(self, path, obj):
        with open(path, "w") as fh:
            fh.write(obj if isinstance(obj, str) else self.json.dumps(obj))

    def go(self, *numbers, mutate=None):
        f = feed(*numbers)
        if mutate:
            mutate(f)
        self.write(self.feed, f)
        rc = watcher.run(self.state, self.config, watcher.make_sender("", "", ""), self.feed)
        with open(self.state) as fh:
            return rc, self.json.load(fh)

    def test_odd_label_still_alerts(self):
        self.go("5702")
        def odd(f):
            f["data"]["floor_plans"][0]["bedroom_label"] = 2
        rc, state = self.go("5702", "5901", mutate=odd)
        self.assertEqual(rc, 0)
        self.assertIn("5901", state["known"])

    def test_crash_is_counted_and_alerted(self):
        from unittest import mock
        self.go("5702")
        real = watcher.apply_success

        def crash(state, *args):
            real(state, *args)          # clears the failure count, then dies
            raise TypeError("unexpected value")

        with mock.patch.object(watcher, "apply_success", crash):
            for expected in (1, 2, 3, 4):
                rc, state = self.go("5702")
                self.assertEqual(rc, 1)
                self.assertEqual(state["failures"], expected)
        self.assertTrue(state["broken_alerted"])
        self.assertIn("5702", state["known"])

    def test_bad_config_is_counted(self):
        self.go("5702")
        for bad in ('{"min_floor": 52,}', '{"min_floor": "52"}', '{"min_floor": 52, "units": 5702}'):
            self.write(self.config, bad)
            rc, state = self.go("5702")
            self.assertEqual(rc, 1)
        self.assertEqual(state["failures"], 3)
        self.assertTrue(state["broken_alerted"])

    def test_several_maps_is_a_failure(self):
        html = ('"href":"https://sightmap.com/app/api/v1/a/sightmaps/1" '
                '"href":"https://sightmap.com/app/api/v1/b/sightmaps/2"')
        with self.assertRaises(watcher.SeveralMapsError):
            watcher.discover_feed_url(html)


class SenderTests(unittest.TestCase):
    def sender(self, issue_ok, topic="topic-x"):
        from unittest import mock
        calls = []
        p1 = mock.patch.object(watcher, "send_issue",
                               lambda repo, token, msg: calls.append("issue") or issue_ok)
        p2 = mock.patch.object(watcher, "send_ntfy",
                               lambda topic, msg: calls.append("ntfy") or True)
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)
        return watcher.make_sender(topic, "me/repo", "tok"), calls

    def test_issue_decides_and_push_follows(self):
        send, calls = self.sender(True)
        self.assertTrue(send({"title": "t", "message": "m"}))
        self.assertEqual(calls, ["issue", "ntfy"])

    def test_failed_issue_means_not_delivered_and_no_push(self):
        send, calls = self.sender(False)
        self.assertFalse(send({"title": "t", "message": "m"}))
        self.assertEqual(calls, ["issue"])

    def test_issue_body_mentions_the_owner(self):
        import json
        from unittest import mock
        seen = {}

        class Resp:
            status = 201
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake(req, timeout=None):
            seen["url"], seen["body"] = req.full_url, json.loads(req.data)
            return Resp()

        with mock.patch.object(watcher.urllib.request, "urlopen", fake):
            self.assertTrue(watcher.send_issue("me/repo", "tok", {"title": "T", "message": "M"}))
        self.assertEqual(seen["url"], "https://api.github.com/repos/me/repo/issues")
        self.assertEqual(seen["body"]["title"], "T")
        self.assertIn("@me", seen["body"]["body"])


if __name__ == "__main__":
    unittest.main()
