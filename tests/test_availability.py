from unittest import TestCase
from unittest.mock import patch, Mock
from datetime import datetime, UTC
from agent_calendar.__main__ import run, parser
from agent_calendar import Problem
from agent_calendar.availability import people
from agent_calendar.dav import D
from test_meetings import fixture, href


class Availability(TestCase):
    def setUp(self):
        self.cl = fixture()
        self.cals = [dict(path="/events/", name="Me"), dict(path="/a/", name="Alice")]
        self.cl.discover = Mock(return_value=self.cals)
        self.cl.p.update(calendar_name="Me", aliases={"a": "/a/"}, timezone="UTC")
        self.opts = " --profile demo --from 2027-01-11 --to 2027-01-12 --minutes 30 --hours 09:00-10:00 --with a"
        self.row = dict(
            start=datetime(2027, 1, 11, 9, tzinfo=UTC),
            end=datetime(2027, 1, 11, 9, 30, tzinfo=UTC),
            busy=True,
            uid="x",
            summary="secret",
        )

    def call(self, op):
        with (
            patch("agent_calendar.__main__.Client", return_value=self.cl),
            patch("agent_calendar.__main__.profile", return_value=self.cl.p),
        ):
            return run(parser().parse_args(op.split()))[0]

    def test_address_and_partial(self):
        from agent_calendar.dav import C

        self.cl.pathmap["/a/"] = {D + "owner": href("/user/")}
        self.cl.pathmap["/events/"][D + "owner"] = href("/other/")
        for email, expected in [
            ("straße@example.org", []),
            ("Alice@example.org", ["Alice@example.org"]),
        ]:
            self.cl.pathmap["/user/"][C + "calendar-user-address-set"] = href(
                "mailto:" + email
            )
            self.assertEqual(
                self.call("people show --profile demo --name Alice")["owner_emails"],
                expected,
            )
        self.cals[1]["name"] = "Alice Smith"
        with self.assertRaises(Problem):
            self.call("people show --profile demo --name Smith")

    def test_partial_read(self):
        from http.client import IncompleteRead
        from xml.etree.ElementTree import ParseError

        for err in (IncompleteRead(b""), ParseError()):
            self.cl.read = Mock(side_effect=[[], err])
            self.assertFalse(self.call("availability" + self.opts)["complete"])

    def test_matrix(self):
        self.cl.read = Mock(side_effect=[[self.row], []])
        got = self.call("availability" + self.opts)
        self.assertNotIn("secret", str(got))
        self.assertEqual(
            [s["states"] for s in got["slots"]], [["busy", "free"], ["free", "free"]]
        )

    def test_unknown(self):
        self.cl.read = Mock(side_effect=[[], Problem("private", 3)])
        got = self.call("availability" + self.opts)
        self.assertFalse(got["complete"])
        self.assertFalse(got["slots"][0]["all_free"])
        self.assertEqual(got["slots"][0]["states"][1], "unknown")

    def test_people(self):
        found = self.call("people search --profile demo --name ali")
        self.assertEqual(found["items"], [dict(name="Alice", aliases=["a"])])
        self.cl.pathmap["/a/"] = {D + "owner": href("/user/")}
        self.assertFalse(self.call("people show --profile demo --name a")["unique"])
        self.cl.pathmap["/events/"][D + "owner"] = href("/other/")
        self.assertTrue(self.call("people show --profile demo --name a")["unique"])
        with self.assertRaises(Problem):
            people(self.cl, self.cals, "/events/", {}, "show", "Me")

    def test_exclusion(self):
        cal = Mock()
        cal.walk.return_value = [{}]
        self.cl.lookup = Mock(return_value=("/events/x", cal, "etag"))
        self.cl.read = Mock(
            side_effect=[[self.row], [self.row], [], [self.row], [], [self.row]]
        )
        self.assertEqual(
            self.call("free" + self.opts + " --ignore-uid x")["free"][0]["minutes"], 30
        )
        self.assertEqual(
            self.call("free" + self.opts + " --ignore-uid x")["free"][0]["minutes"], 60
        )
        cal.walk.return_value = [dict(RRULE="daily")]
        with self.assertRaises(Problem):
            self.call("free" + self.opts + " --ignore-uid x")
        with self.assertRaises(Problem):
            parser().parse_args(
                ("book" + self.opts + " --ignore-uid x --input -").split()
            )
