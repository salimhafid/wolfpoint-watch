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
        self.assertIn("no longer listed", send.sent[1]["message"])
        check(state, ["5702", "1208"], send)
        self.assertEqual(len(send.sent), 3)
        self.assertIn("5702 is available", send.sent[2]["title"])

    def test_brief_absence_does_not_alert_twice(self):
        state, send = watcher.new_state(), Recorder()
        check(state, ["5702", "1208"], send)
        check(state, ["1208"], send)
        check(state, ["5702", "1208"], send)
        self.assertEqual(len(send.sent), 1)
        self.assertNotIn("missing", state["known"]["5702"])
        # the miss count restarts after the unit came back
        check(state, ["1208"], send)
        self.assertIn("5702", state["known"])

    def change(self, state, send, numbers=("5702",), **fields):
        f = feed(*numbers)
        f["data"]["units"][0].update(fields)
        watcher.apply_success(state, watcher.parse_units(f), CONFIG, send, "now")

    def test_price_and_date_changes_alert_once_in_one_message(self):
        state, send = watcher.new_state(), Recorder()
        check(state, ["5702"], send)
        for _ in range(2):
            self.change(state, send, price=3400, display_available_on="Available Now")
        self.assertEqual(len(send.sent), 2)
        self.assertEqual(send.sent[1]["message"],
                         "Unit 5702: price $3,500/mo → $3,400/mo; Available Jan 6th → Available Now")

    def test_rolling_raw_date_is_not_an_update(self):
        state, send = watcher.new_state(), Recorder()
        check(state, ["5702"], send)
        self.change(state, send, available_on="2027-01-07")
        self.assertEqual(len(send.sent), 1)

    def test_undelivered_changes_are_retried(self):
        state = watcher.new_state()
        check(state, ["5702", "5405", "1208"], Recorder())
        check(state, ["5702", "1208"], Recorder())
        bad, good = Recorder(ok=False), Recorder()
        self.change(state, bad, ("5702", "1208"), price=3400)
        self.assertEqual(state["known"]["5702"]["price"], 3500)
        self.assertIn("5405", state["known"])
        self.change(state, good, ("5702", "1208"), price=3400)
        self.assertEqual([m["title"] for m in good.sent], ["Wolf Point East: 2 units updated"])
        self.assertEqual(state["known"]["5702"]["price"], 3400)
        self.assertNotIn("5405", state["known"])

    def test_unit_dropped_by_config_is_not_reported_as_gone(self):
        state, send = watcher.new_state(), Recorder()
        check(state, ["5702", "5309"], send)
        check(state, ["5702", "5309"], send, dict(CONFIG, min_floor=55))
        self.assertEqual(len(send.sent), 1)
        self.assertEqual(list(state["known"]), ["5702"])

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

    def test_one_failure_stays_quiet(self):
        state, send = watcher.new_state(), Recorder()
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

    def test_state_file_is_only_written_on_change(self):
        self.go("5702")
        os.utime(self.state, (0, 0))
        self.go("5702")
        self.assertEqual(os.stat(self.state).st_mtime, 0)
        self.go("5702", "5901")
        self.assertGreater(os.stat(self.state).st_mtime, 0)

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
    SMTP = {"user": "me@example.com", "password": "pw", "host": "mail.example.com",
            "to": "you@example.com"}

    def sender(self, issue_ok, topic="topic-x", email_ok=None):
        from unittest import mock
        calls = []
        p1 = mock.patch.object(watcher, "send_issue",
                               lambda repo, token, msg: calls.append("issue") or issue_ok)
        p2 = mock.patch.object(watcher, "send_ntfy",
                               lambda topic, msg: calls.append("ntfy") or True)
        p3 = mock.patch.object(watcher, "send_email",
                               lambda smtp, msg: calls.append("email") or email_ok)
        for p in (p1, p2, p3):
            p.start()
            self.addCleanup(p.stop)
        smtp = None if email_ok is None else self.SMTP
        return watcher.make_sender(topic, "me/repo", "tok", smtp), calls

    def test_email_replaces_the_issue(self):
        send, calls = self.sender(True, email_ok=True)
        self.assertTrue(send({"title": "t", "message": "m"}))
        self.assertEqual(calls, ["email", "ntfy"])

    def test_failed_email_falls_back_to_an_issue(self):
        send, calls = self.sender(True, email_ok=False)
        self.assertTrue(send({"title": "t", "message": "m"}))
        self.assertEqual(calls, ["email", "issue", "ntfy"])

    def test_email_settings(self):
        self.assertIsNone(watcher.smtp_settings({"SMTP_USER": "a@b.c", "SMTP_PASSWORD": ""}))
        got = watcher.smtp_settings({"SMTP_USER": "a@b.c", "SMTP_PASSWORD": "x", "EMAIL_TO": ""})
        self.assertEqual((got["to"], got["host"]), ("a@b.c", "smtp.gmail.com"))

    def test_email_contents_and_failure(self):
        from unittest import mock
        with mock.patch.object(watcher.smtplib, "SMTP_SSL") as smtp:
            server = smtp.return_value.__enter__.return_value
            smtp.return_value.__exit__.return_value = False
            self.assertTrue(watcher.send_email(self.SMTP, {"title": "T", "message": "$1 → $2"}))
            mail = server.send_message.call_args[0][0]
            self.assertEqual((mail["Subject"], mail["To"]), ("T", "you@example.com"))
            self.assertIn("$1 → $2", mail.get_content())
            server.login.side_effect = watcher.smtplib.SMTPAuthenticationError(535, b"no")
            self.assertFalse(watcher.send_email(self.SMTP, {"title": "T", "message": "M"}))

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
