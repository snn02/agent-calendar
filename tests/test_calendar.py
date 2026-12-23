import unittest
from unittest.mock import patch, Mock
from datetime import timedelta
from zoneinfo import ZoneInfo
from agent_calendar.events import draft, create, expand
from agent_calendar.dav import resolve, Client, multi
from agent_calendar.schedule import windows, occupied, categories, instant, agenda
from agent_calendar import Problem
from agent_calendar.__main__ import run, parser, unique

Z = ZoneInfo("Europe/Moscow")
A = instant("2027-01-11", Z)
B = A + timedelta(days=1)
OBJ = dict(
    key="example-1",
    summary="Тест",
    category="Работа",
    project="А",
    color="gold",
    description="one\ntwo",
    start="2027-01-11T09:00:00+03:00",
    end="2027-01-11T10:00:00+03:00",
)
CALS = [
    {"path": "/a/", "name": "Анна Иванова"},
    {"path": "/b/", "name": "Анна Волкова"},
]


class Events(unittest.TestCase):
    def test_roundtrip(self):
        data, e = draft(OBJ, Z)
        self.assertEqual(expand(data, A, B, Z), [e])
        self.assertIn("09:00–10:00", agenda([e], A, B, Z))
        self.assertEqual(expand(data, B, B + timedelta(days=1), Z), [])
        self.assertNotIn(b"ATTENDEE", data)
        self.assertNotIn(b"VALARM", data)

    def test_all_day_repeat_exception(self):
        data, _ = draft(dict(OBJ, start="2027-01-11", end="2027-01-12"), Z)
        data = data.replace(
            b"END:VEVENT",
            b"RRULE:FREQ=DAILY;COUNT=3\r\nEXDATE;VALUE=DATE:20270112\r\nEND:VEVENT",
        )
        items = expand(data, A, B + timedelta(days=3), Z)
        self.assertEqual([e["start"] for e in items], [A, A + timedelta(days=2)])
        self.assertFalse(list(windows(items, A, B, Z, "09:00-17:00", 30, False)))

    def test_legacy_and_privacy(self):
        data, _ = draft(
            dict(OBJ, category="", description="Категория: Проекты\nСекрет"), Z
        )
        rows = categories(expand(data, A, B, Z), A + timedelta(hours=9, minutes=30), B)
        self.assertEqual(rows[0]["category"], "проекты")
        self.assertEqual(rows[0]["seconds"], 1800)
        self.assertNotIn("Секрет", str(rows))
        self.assertNotIn("summary", rows[0])

    def test_stored_metadata_without_external_profile(self):
        from agent_calendar.events import parse, item

        data, _ = draft(dict(OBJ, category="", project=""), Z)
        event = parse(data).walk("VEVENT")[0]
        event.add("X-WORK-TIME-META", '{"project":"Demo","category":"Test"}')
        result = item(event, Z)
        self.assertEqual((result["project"], result["category"]), ("Demo", "test"))

    def test_no_injection(self):
        for change in (
            dict(summary="X\r\nATTENDEE:abc"),
            dict(start="2027-01-11T10:00"),
            dict(key="../"),
            dict(color="bad"),
            dict(url="invalid"),
            dict(end=OBJ["start"]),
        ):
            with self.assertRaises(Problem):
                draft(dict(OBJ, **change), Z)
        with self.assertRaises(Problem):
            unique([("summary", "a"), ("summary", "b")])

    def test_unexpected_readback(self):
        data, event = draft(OBJ, Z)
        for extra in (
            b"ATTENDEE:mailto:demo@example.org",
            b"BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:-PT15M\r\nEND:VALARM",
            b"UID:wrong",
        ):
            client = Mock()
            bad = data.replace(b"END:VEVENT", extra + b"\r\nEND:VEVENT")
            client.request.side_effect = [
                (404, b"", None),
                (201, b"", None),
                (200, bad, None),
            ]
            with self.assertRaises(Problem) as ex:
                create(client, "/mine/", data, event, Z)
            self.assertEqual(ex.exception.code, 5)

    def test_write_guard(self):
        data, event = draft(OBJ, Z)
        client = Mock()
        client.request.side_effect = [
            (404, b"", None),
            (201, b"", None),
            (200, data, None),
        ]
        self.assertTrue(create(client, "/mine/", data, event, Z)["verified"])
        self.assertEqual(
            client.request.call_args_list[1].kwargs, {"If-None-Match": "*"}
        )
        client.request.side_effect = [(200, data, None)]
        self.assertFalse(create(client, "/mine/", data, event, Z)["created"])
        client.request.side_effect = [(200, data, None)]
        with self.assertRaises(Problem):
            create(client, "/mine/", data, dict(event, color="red"), Z)

    def test_uncertain_never_retries(self):
        data, event = draft(OBJ, Z)
        for reply in ([TimeoutError("private")], [(201, b"", None), (404, b"", None)]):
            client = Mock()
            client.request.side_effect = [(404, b"", None)] + reply
            with self.assertRaises(Problem) as ex:
                create(client, "/mine/", data, event, Z)
            self.assertEqual(ex.exception.code, 5)
            self.assertNotIn("private", str(ex.exception))
            self.assertEqual(
                sum(call.args[0] == "PUT" for call in client.request.call_args_list), 1
            )


class Calendar(unittest.TestCase):
    def test_discovery(self):
        with self.assertRaises(Problem) as ex:
            resolve(CALS, "Анна", {})
        self.assertNotIn("Иванова", str(ex.exception))
        with self.assertRaises(Problem):
            resolve([dict(name="Жанна", path="/other/")], "Анна", {})
        self.assertEqual(resolve(CALS, "иванова", {}), "/a/")
        self.assertEqual(resolve(CALS, "Аня", {"аня": "/b/"}), "/b/")
        for name in ("Анна", "Олег", ""):
            with self.assertRaises(Problem):
                resolve(CALS, name, {})

    def test_connection(self):
        for url in (
            "http://example.org",
            "https://u:p@example.org/",
            "https://example.org/?token=a",
            "https://example.org/#frag",
        ):
            with self.assertRaises(Problem):
                Client({"url": url}, ("u", "p"))
        client = Client({"url": "https://example.org"}, ("u", "p"))
        for href in (
            "//other.example.org",
            "https://example.org:8080",
            "https://other.example.org",
            "/a/%2e%2e/b",
        ):
            with self.assertRaises(Problem):
                client.path(href)
        with self.assertRaises(Problem):
            list(
                multi(
                    b'<multistatus xmlns="DAV:"><response><status>HTTP/1.1 403</status></response></multistatus>'
                )
            )

    def test_intersection(self):
        def event(i, j, busy=True):
            return dict(
                start=A + timedelta(hours=i), end=A + timedelta(hours=j), busy=busy
            )

        events = [
            event(8, 10),
            event(9, 11),
            event(11, 12),
            event(14, 15),
            event(12, 14, False),
        ]
        self.assertEqual(len(occupied(events, A, B)), 2)
        self.assertEqual(
            list(windows(events, A, B, Z, "09:00-16:00", 90, True)),
            [(A + timedelta(hours=12), A + timedelta(hours=14))],
        )
        self.assertEqual(
            list(windows([], A - timedelta(days=1), A, Z, "09:00-16:00", 30, True)), []
        )

    def test_dst(self):
        zone = ZoneInfo("Europe/Berlin")
        self.assertEqual(
            instant("2027-03-29", zone) - instant("2027-03-28", zone),
            timedelta(hours=23),
        )

    @patch("agent_calendar.__main__.create")
    @patch(
        "agent_calendar.__main__.payload", return_value=dict(summary="Demo", key="demo")
    )
    @patch("agent_calendar.__main__.Client")
    @patch(
        "agent_calendar.__main__.profile",
        return_value=dict(timezone="Europe/Moscow", aliases={}),
    )
    def test_lost_slot_or_denied(self, p, c, inp, write):
        client = c.return_value
        client.discover.return_value = CALS
        client.own.return_value = "/a/"
        args = parser().parse_args(
            "book --profile demo --from 2099-01-11 --to 2099-01-12 --minutes 30 --with Волкова --input - --at 2099-01-11T09:00:00+03:00 --confirm".split()
        )
        for rows in (
            [
                [],
                [dict(start=instant(args.at, Z), end=instant(args.end, Z), busy=True)],
            ],
            [PermissionError()],
        ):
            client.read.side_effect = rows
            with self.assertRaises((Problem, PermissionError)):
                run(args)
            write.assert_not_called()
        client.read.side_effect = [[], []]
        run(args)
        self.assertEqual(write.call_args.args[1], "/a/")
