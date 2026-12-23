from unittest import TestCase
from unittest.mock import Mock, patch
from xml.etree.ElementTree import Element, SubElement
from pathlib import Path
from tempfile import TemporaryDirectory
from icalendar import Calendar
from agent_calendar import Problem, meetings, profiles
from agent_calendar.__main__ import parser, run
from agent_calendar.dav import C, D, Client


def href(s):
    e = Element("prop")
    SubElement(e, D + "href").text = s
    return e


def props(box, permission):
    kind = Element("kind")
    SubElement(kind, C + box)
    rights = Element("set")
    SubElement(SubElement(rights, D + "privilege"), permission)
    return {
        D + "resourcetype": kind,
        D + "current-user-privilege-set": rights,
        D + "owner": href("/user/"),
    }


def fixture():
    client = Client({"url": "https://example.org/"}, ("me", "fake"))
    client.request = Mock(return_value=(200, b"", "1, calendar-auto-schedule"))
    by_path = {
        "/": {D + "current-user-principal": href("/user/")},
        "/user/": {
            C + "calendar-user-address-set": href("mailto:owner@example.org"),
            C + "schedule-inbox-URL": href("/in/"),
            C + "schedule-outbox-URL": href("/out/"),
        },
        "/in/": props("schedule-inbox", C + "schedule-deliver-reply"),
        "/out/": props("schedule-outbox", C + "schedule-send"),
        "/events/": props("calendar", D + "write"),
    }
    client.prop = Mock(side_effect=lambda path, fields: [(path, by_path[path])])
    client.pathmap = by_path
    return client


class MeetingTests(TestCase):
    def test_mismatch_and_invalid_email(self):
        cl = fixture()
        cl.prop.side_effect = lambda path, fields: [("/wrong/", cl.pathmap[path])]
        with self.assertRaises(Problem):
            meetings.capabilities(cl, "/events/")
        cl = fixture()
        cl.pathmap["/user/"][C + "calendar-user-address-set"] = href("mailto:@")
        self.assertFalse(meetings.capabilities(cl, "/events/")[0]["can_create"])
        cl.pathmap["/events/"].pop(D + "resourcetype")
        with self.assertRaises(Problem):
            meetings.capabilities(cl, "/events/")

    def test_rights(self):
        cl = fixture()
        info, _ = meetings.capabilities(cl, "/events/")
        self.assertTrue(info["can_create"] and info["receive_reply"])
        self.assertNotIn("example", str(info))
        cl.request.assert_called_once_with("OPTIONS", "/events/")
        cl.p["read_only"] = True
        self.assertFalse(meetings.capabilities(cl, "/events/")[0]["can_create"])

    def test_missing_or_foreign(self):
        cl = fixture()
        cl.pathmap["/user/"].pop(C + "schedule-outbox-URL")
        self.assertFalse(meetings.capabilities(cl, "/events/")[0]["can_create"])
        cl.pathmap["/user/"][C + "schedule-outbox-URL"] = href(
            "https://other.invalid/out/"
        )
        with self.assertRaises(Problem):
            meetings.capabilities(cl, "/events/")

    def test_no_autoschedule(self):
        cl = fixture()
        cl.request.return_value = (200, b"", "calendar-schedule")
        self.assertFalse(meetings.capabilities(cl, "/events/")[0]["can_cancel"])

    def test_status(self):
        cl = fixture()
        cal = Calendar.from_ical(
            "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:id\r\nORGANIZER:mailto:owner@example.org\r\nATTENDEE;PARTSTAT=ACCEPTED;SCHEDULE-STATUS=2.0:mailto:a@example.org\r\nATTENDEE;RSVP=TRUE:mailto:b@example.org\r\nATTENDEE;PARTSTAT=X-CUSTOM:mailto:c@example.org\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        cl.lookup = Mock(return_value=("unused", cal, '"1"'))
        r = meetings.status(cl, "/events/", "id")
        self.assertTrue(r["is_organizer"])
        self.assertEqual(
            [x["partstat"] for x in r["attendees"]],
            ["ACCEPTED", "NEEDS-ACTION", "UNKNOWN"],
        )
        self.assertEqual(r["attendees"][0]["schedule_status"], "2.0")
        self.assertTrue(r["attendees"][1]["rsvp"])
        cl.request.assert_not_called()
        del cal.walk("VEVENT")[0]["ATTENDEE"]
        with self.assertRaises(Problem):
            meetings.status(cl, "/events/", "id")

    def test_config(self):
        with (
            TemporaryDirectory() as folder,
            patch.object(profiles, "root", return_value=Path(folder) / "profiles"),
        ):
            profiles.save("demo", dict(calendar_name="Demo", timezone="UTC"))
            f = Path(folder) / "settings.json"
            for data in [
                None,
                "{}",
                "{",
                '{"planning":{"profile":"demo","calendar":"Other"}}',
                '{"planning":1,"planning":{"profile":"demo","calendar":"Demo"}}',
            ]:
                if data:
                    f.write_text(data)
                with self.assertRaises(Problem):
                    profiles.configured("planning")
            f.write_text('{"planning":{"profile":"demo","calendar":"Demo"}}')
            self.assertEqual(profiles.configured("planning")[0], "demo")
            with patch("agent_calendar.__main__.Client") as client:
                client.return_value.discover.return_value = []
                self.assertTrue(run(parser().parse_args(["check"]))[0]["connected"])

    def test_cli_guards(self):
        for args in [
            "book --from 2099-01-01 --to 2099-01-02 --minutes 15 --input -",
            "add --input - --confirm",
            "check --role planning --profile x",
            "meeting status --confirm",
        ]:
            with self.assertRaises(Problem):
                parser().parse_args(args.split())
