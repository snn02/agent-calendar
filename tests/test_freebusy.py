from unittest import TestCase
from unittest.mock import Mock, patch

from icalendar import Calendar

from agent_calendar import Problem
from agent_calendar.__main__ import parser, run
from agent_calendar.dav import C, D, Client
from test_meetings import fixture, href, props


PERIOD = " --profile demo --from 2030-01-11 --to 2030-01-12"
TARGET = " --email alice@example.org"
OPTIONS = PERIOD + " --minutes 30 --hours 09:00-10:00 --with-email alice@example.org"
BUSY = "FREEBUSY:20300111T090000Z/PT30M"


def response(body, periods=BUSY):
    request = Calendar.from_ical(body)
    assert request["METHOD"] == "REQUEST"
    item, = request.subcomponents
    assert item.name == "VFREEBUSY"
    target = str(item["ATTENDEE"])
    assert target in ("mailto:alice@example.org", "mailto:bob@example.org")
    data = body.decode().replace("METHOD:REQUEST", "METHOD:REPLY")
    data = data.replace("END:VFREEBUSY", periods + "\r\nEND:VFREEBUSY")
    return f"""<schedule-response xmlns="urn:ietf:params:xml:ns:caldav">
    <response><recipient><href xmlns="DAV:">{target}</href></recipient>
    <request-status>2.0;Success</request-status>
    <calendar-data>{data}</calendar-data></response></schedule-response>""".encode()


class FreeBusyTests(TestCase):
    def setUp(self):
        cl = self.cl = fixture()
        cl.discover = Mock(return_value=[
            dict(path="/events/", name="Me"), dict(path="/team/", name="Team")
        ])
        cl.p.update(calendar_name="Me", aliases={}, timezone="UTC")
        cl.read = Mock(return_value=[])
        self.periods = BUSY
        cl.request.side_effect = lambda method, path, body: (
            200, response(body, self.periods), None
        )

    def call(self, cmd):
        with (
            patch("agent_calendar.__main__.Client", return_value=self.cl),
            patch("agent_calendar.__main__.profile", return_value=self.cl.p),
            patch("agent_calendar.__main__.payload", return_value=dict(key="abc", summary="Demo")),
        ):
            return run(parser().parse_args(cmd.split()))[0]

    def test_only_requested_address(self):
        self.cl.pathmap["/out/"] = props("schedule-outbox", C + "schedule-send-freebusy")
        self.periods = (
            "FREEBUSY;FBTYPE=FREE:20300111T080000Z/PT1H\n"
            "FREEBUSY;FBTYPE=BUSY-TENTATIVE:20300111T090000Z/PT15M,"
            "20300111T091500Z/20300111T093000Z\n"
            "FREEBUSY;FBTYPE=BUSY-UNAVAILABLE:20300111T110000Z/PT1H"
        )
        got = self.call("busy" + PERIOD + TARGET)
        self.assertEqual([r["minutes"] for r in got["busy"]], [30, 60])
        self.assertNotIn("example", str(got))
        self.cl.read.assert_not_called()
        method, path, body = self.cl.request.call_args.args
        self.assertEqual((method, path), ("POST", "/out/"))
        self.assertNotIn(b"VEVENT", body)

    def test_empty_reply_and_buffers(self):
        self.periods = ""
        self.assertEqual(self.call("busy" + PERIOD + TARGET)["busy"], [])
        self.periods = BUSY
        got = self.call(
            "free" + OPTIONS.replace("--minutes 30", "--minutes 15") + " --buffer-after 15"
        )
        self.assertEqual(got["free"][0]["minutes"], 15)
        self.assertIn(b"DTSTART:20300110T234500Z", self.cl.request.call_args.args[2])

    def test_matrix_partial(self):
        def send(method, path, body):
            if b"bob@" in body:
                raise TimeoutError("private")
            return 200, response(body), None

        self.cl.request.side_effect = send
        got = self.call("availability" + OPTIONS + " --with Team --with-email bob@example.org")
        self.assertFalse(got["complete"])
        self.assertEqual(got["columns"][-2:], [{"email_index": 1}, {"email_index": 2}])
        self.assertEqual(got["slots"][0]["states"], ["free", "free", "busy", "unknown"])
        self.assertFalse(any(slot["all_free"] for slot in got["slots"]))
        self.assertNotIn("example", str(got))
        self.assertEqual(self.cl.request.call_count, 2)
        for call in self.cl.request.call_args_list:
            self.assertEqual(call.args[2].count(b"ATTENDEE:"), 1)

    def test_failed_or_ambiguous_reply(self):
        for old, new in [
            (b"2.0;", b"2.1;"), (b"2.0;", b"3.7;"), (b"alice@", b"other@"),
            (b"UID:", b"UID:X"), (b"owner@", b"other@"), (b"REPLY", b"REQUEST"),
            (b"ATTENDEE:mailto:alice", b"ATTENDEE:mailto:other"),
            (b"20300112T000000Z", b"20300111T220000Z"),
            (b"FREEBUSY:2030", b"FREEBUSY;FBTYPE=BUSY;FBTYPE=FREE:2030"),
            (b"PT30M", b"INVALID"), (b"PT30M", b"PT0S"),
            (b"090000Z", b"090000"), (b"PT30M", b"PT30M,broken"),
            (b"</response>", b"</response><response/>"),
            (b"<schedule-response", b"<!DOCTYPE attack><schedule-response"),
            (b"END:VFREEBUSY", b"REQUEST-STATUS:3.7;Failed\nEND:VFREEBUSY"),
        ]:
            with self.subTest(change=(old, new)):
                self.cl.request.side_effect = lambda m, p, body: (
                    200, response(body).replace(old, new), None
                )
                with self.assertRaises(Problem) as failure:
                    self.call("free" + OPTIONS)
                self.assertEqual(failure.exception.code, 4)
                self.assertNotIn("example", str(failure.exception))

    @patch("agent_calendar.__main__.create")
    def test_contradictions_never_open_a_slot(self, create):
        for old, new in [
            (b"</response>", b'<error xmlns="DAV:"><need-privileges/></error></response>'),
            (b"ATTENDEE:", b"ATTENDEE;SCHEDULE-STATUS=3.7:"),
            (b"ORGANIZER:", b"ORGANIZER;SCHEDULE-STATUS=5.1:"),
            (b"ATTENDEE:", b"ATTENDEE;SCHEDULE-STATUS=3.7;SCHEDULE-STATUS=2.0:"),
            (b"ORGANIZER:", b"ORGANIZER;schedule-status=5.1;SCHEDULE-\r\n STATUS=2.0:"),
            (b"DTSTAMP:", b"X-STAMP:"),
            (b"VERSION:", b"X-VERSION:"),
            (b"PRODID:", b"X-PRODID:"),
        ]:
            with self.subTest(field=old):
                self.cl.request.side_effect = lambda m, p, body: (
                    200, response(body, "").replace(old, new), None
                )
                got = self.call("availability" + OPTIONS)
                self.assertFalse(got["complete"])
                self.assertEqual(got["slots"][0]["states"], ["free", "unknown"])
                self.assertFalse(any(slot["all_free"] for slot in got["slots"]))
                with self.assertRaises(Problem):
                    self.call("book" + OPTIONS + " --input - --confirm --at 2030-01-11T09:00:00Z")
        create.assert_not_called()

    def test_outbox_gates(self):
        for key, prop, value in [
            ("/user/", C + "schedule-outbox-URL", href("https://other.invalid/out/")),
            ("/out/", D + "owner", href("/other/")),
            ("/out/", D + "resourcetype", href("/out/")),
            ("/out/", D + "current-user-privilege-set", href("/out/")),
        ]:
            with patch.dict(self.cl.pathmap[key], {prop: value}):
                with self.assertRaises(Problem):
                    self.call("busy" + PERIOD + TARGET)
                self.assertFalse(self.call("availability" + OPTIONS)["complete"])
        self.cl.p["read_only"] = True
        with self.assertRaises(Problem):
            self.call("busy" + PERIOD + TARGET)
        self.cl.request.assert_not_called()

    def test_reject_invalid_targets_before_post(self):
        for cmd in [
            "free" + OPTIONS + " --with-email ALICE@example.org",
            "free" + OPTIONS + " --with-email owner@example.org",
            "free" + OPTIONS + " --with-email mailto:bob@example.org",
            "free" + OPTIONS + " --with Team" * 20,
            "busy" + PERIOD.replace("01-12", "05-12") + TARGET,
            "busy" + PERIOD + TARGET + ",bob@example.org",
        ]:
            with self.assertRaises(Problem):
                self.call(cmd)
        self.cl.request.assert_not_called()

    @patch("agent_calendar.__main__.create")
    def test_recheck_before_book(self, create):
        cmd = "book" + OPTIONS + " --input -"
        self.periods = ""
        self.assertEqual(self.call(cmd)["email_count"], 1)
        cmd += " --confirm --at 2030-01-11T09:00:00Z"
        self.periods = BUSY
        with self.assertRaises(Problem):
            self.call(cmd)
        self.cl.request.side_effect = TimeoutError()
        with self.assertRaises(Problem):
            self.call(cmd)
        self.assertEqual(self.cl.request.call_count, 3)
        create.assert_not_called()

    @patch("http.client.HTTPSConnection")
    def test_calendar_transport(self, connection):
        client = Client({"url": "https://example.org/"}, ("me", "fake"))
        conn = connection.return_value
        conn.getresponse.return_value.status = 200
        conn.getresponse.return_value.length = 0
        conn.getresponse.return_value.read.return_value = b""
        client.request("POST", "/out/", b"test")
        headers = conn.request.call_args.args[3]
        self.assertEqual(headers["Content-Type"], "text/calendar; charset=utf-8")
        client.p["read_only"] = True
        with self.assertRaises(Problem):
            client.request("POST", "/out/", b"test")
        conn.request.assert_called_once()
