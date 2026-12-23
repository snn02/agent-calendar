from unittest import TestCase
from unittest.mock import patch, Mock
from agent_calendar.dav import Client, C
from agent_calendar.events import draft
from agent_calendar import Problem
from agent_calendar.__main__ import run, parser
from datetime import UTC
from xml.etree.ElementTree import Element


class Lookup(TestCase):
    def setUp(self):
        self.client = Client({"url": "https://example.org"}, ("test", "fake"))
        data, _ = draft(
            dict(
                key="one",
                summary="План",
                category="Работа",
                project="А",
                start="2027-01-11",
                end="2027-01-12",
            ),
            UTC,
        )
        self.data = data.replace(b"ac-one@agent-calendar", b"third&party").replace(
            b"END:VEVENT", b"ATTENDEE;CN=Anna:mailto:demo@example.org\r\nEND:VEVENT"
        )
        prop = Element("data")
        prop.text = self.data.decode()
        self.row = {C + "calendar-data": prop}
        self.client.query = Mock(return_value=[("/own/one.ics", self.row)])
        self.client.request = Mock(return_value=(200, self.data, '"1"'))
        self.client.discover = Mock(return_value=[])
        self.client.own = Mock(return_value="/own/")

    def test_scope_and_exact_match(self):
        self.assertIsNone(self.client.lookup("/own/", "third"))
        for href in (
            "/other/a.ics",
            "https://other.example.org/own/a.ics",
            "/own/a%2fb.ics",
            "/own/%252E%252E",
        ):
            self.client.query.return_value = [(href, self.row)]
            with self.assertRaises(Problem):
                self.client.lookup("/own/", "third&party")
        self.client.request.assert_not_called()

    def test_get(self):
        self.assertEqual(self.client.lookup("/own/", "third&party")[2], '"1"')
        self.assertIn("third&amp;party", self.client.query.call_args.args[2])
        self.client.request.return_value = (
            200,
            self.data.replace(b"third&party", b"other"),
            '"2"',
        )
        with self.assertRaises(Problem):
            self.client.lookup("/own/", "third&party")

    def test_search(self):
        def search(extra):
            args = parser().parse_args(
                (
                    "search --profile demo --from 2027-01-11 --to 2027-01-12 --text ЛАН --category работа --project а "
                    + extra
                ).split()
            )
            with (
                patch(
                    "agent_calendar.__main__.profile", return_value=dict(timezone="UTC")
                ),
                patch("agent_calendar.__main__.Client", return_value=self.client),
            ):
                return run(args)[0]["items"]

        self.assertEqual(len(search("--participant anna")), 1)
        self.assertFalse(search("--participant missing"))
        self.assertNotIn("example.org", str(search("--participant demo")))

    def test_bad_zone_or_orphan_override(self):
        for bad in (
            self.data.replace(
                b"DTSTART;VALUE=DATE:20270111",
                b"DTSTART;TZID=Bad/Unknown:20270111T090000",
            ),
            self.data.replace(
                b"END:VEVENT", b"RECURRENCE-ID;VALUE=DATE:20270111\r\nEND:VEVENT"
            ),
        ):
            self.client.request.return_value = (200, bad, '"1"')
            with (
                patch(
                    "agent_calendar.__main__.profile", return_value=dict(timezone="UTC")
                ),
                patch("agent_calendar.__main__.Client", return_value=self.client),
            ):
                with self.assertRaises(Problem):
                    run(
                        parser().parse_args(
                            ["get", "--profile", "demo", "--uid", "third&party"]
                        )
                    )
