from datetime import UTC
from unittest import TestCase
from unittest.mock import Mock, patch
from tempfile import TemporaryDirectory
from pathlib import Path
from agent_calendar import Problem
from agent_calendar.invitations import write
from agent_calendar.events import parse
from agent_calendar.__main__ import parser, run
from test_meetings import fixture


class Invitations(TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(
            patch(
                "agent_calendar.invitations.root", return_value=Path(tmp) / "profiles"
            )
        )
        cl = self.cl = fixture()
        cl.p["calendar_name"] = "Demo"
        self.data = None
        self.version = '"1"'
        self.writes = []
        self.obj = dict(
            key="demo",
            summary="План",
            start="2027-01-11T09:00:00Z",
            end="2027-01-11T10:00:00Z",
            organizer="owner@example.org",
            attendees=["Demo@example.org", "b@example.org"],
        )
        self.uid = "ac-demo@agent-calendar"
        self.reply = 204

        def server(method, path, body=None, **headers):
            if method == "OPTIONS":
                return 200, b"", "calendar-auto-schedule"
            if method == "GET":
                return (200, self.data, self.version) if self.data else (404, b"", None)
            self.writes.append((method, headers))
            if self.reply == 412:
                return (412, b"", None)
            self.data = body if method == "PUT" else None
            if self.reply is None:
                raise TimeoutError()
            return self.reply, b"", None

        cl.request = Mock(side_effect=server)
        cl.lookup = Mock(
            side_effect=lambda path, uid, **kwargs: (
                ("/events/ac-demo.ics", parse(self.data), self.version)
                if self.data
                else None
            )
        )

    def call(self, op, obj, token=None):
        return write(
            self.cl,
            "/events/",
            "demo",
            UTC,
            op,
            obj if token is None else dict(obj, confirmation=token),
            token is not None,
        )

    def create(self):
        plan = self.call("create", self.obj)
        self.assertEqual(self.writes, [])
        self.assertEqual(plan["recipients"], self.obj["attendees"])
        self.assertEqual(
            self.call("create", self.obj, plan["confirmation"])["delivery"],
            "unconfirmed",
        )

    def test_roundtrip(self):
        self.create()
        self.assertEqual(self.writes, [("PUT", {"If-None-Match": "*"})])
        with self.assertRaises(Problem):
            self.call("create", self.obj)
        change = dict(
            uid=self.uid,
            changes=dict(
                summary="Новый план",
                start="2027-01-11T10:00:00Z",
                end="2027-01-11T11:00:00Z",
            ),
        )
        plan = self.call("update", change)
        self.assertNotEqual(plan["before"]["start"], plan["after"]["start"])
        self.assertTrue(self.call("update", change, plan["confirmation"])["verified"])
        cancel = dict(uid=self.uid)
        plan = self.call("cancel", cancel)
        self.assertTrue(self.call("cancel", cancel, plan["confirmation"])["cancelled"])
        self.assertEqual(
            self.writes[1:],
            [
                ("PUT", {"If-Match": self.version}),
                ("DELETE", {"If-Match": self.version}),
            ],
        )

    def test_one_revision_per_change_and_no_put_on_cancel(self):
        self.create()
        self.assertIn(b"SEQUENCE:0", self.data)
        self.data = self.data.replace(b"SEQUENCE:0\r\n", b"")
        for version in (1, 2):
            patch = dict(summary=str(version), start=f"2027-01-11T1{version}:00:00Z",
                         end=f"2027-01-11T1{version}:30:00Z")
            obj = dict(uid=self.uid, changes=patch)
            plan = self.call("update", obj)
            self.assertEqual(plan["sequence"], version)
            result = self.call("update", obj, plan["confirmation"])
            self.assertEqual(result["sequence"], version)
            self.assertEqual(self.data.count(b"SEQUENCE:"), 1)
        obj = dict(uid=self.uid)
        self.call("cancel", obj, self.call("cancel", obj)["confirmation"])
        self.assertEqual([x[0] for x in self.writes], ["PUT", "PUT", "PUT", "DELETE"])

    def test_invalid_revision_or_lost_update(self):
        self.create()
        old = self.data
        obj = dict(uid=self.uid, changes={"summary": "Revision"})
        for value in (b"-1", b"2147483647", b"0\r\nSEQUENCE:1"):
            self.data = old.replace(b"SEQUENCE:0", b"SEQUENCE:" + value)
            with self.assertRaises(Problem):
                self.call("update", obj)
        self.data = old
        plan = self.call("update", obj)
        server = self.cl.request.side_effect

        def lost_version(*args, **kwargs):
            code, data, etag = server(*args, **kwargs)
            return code, data.replace(b"SEQUENCE:1", b"SEQUENCE:0"), etag

        self.cl.request.side_effect = lost_version
        with self.assertRaises(Problem) as ex:
            self.call("update", obj, plan["confirmation"])
        self.assertEqual(ex.exception.code, 5)
        self.assertEqual(len(self.writes), 2)

    def test_prevent_replay(self):
        token = self.call("create", self.obj)["confirmation"]
        self.create()
        obj = {"uid": self.uid}
        self.call("cancel", obj, self.call("cancel", obj)["confirmation"])
        with self.assertRaises(Problem):
            self.call("create", self.obj, token)
        self.assertEqual(len(self.writes), 2)

    def test_delegate_and_server_loss(self):
        self.create()
        original = self.data
        self.data = original.replace(b"NEEDS-ACTION", b"DELEGATED")
        with self.assertRaises(Problem):
            self.call("cancel", {"uid": self.uid})
        self.data = original.replace(b"END:VEVENT", b"CLASS:PRIVATE\r\nEND:VEVENT")
        obj = dict(uid=self.uid, changes={"summary": "Revised"})
        plan = self.call("update", obj)
        server = self.cl.request.side_effect

        def stripped(method, *args, **kwargs):
            s, data, v = server(method, *args, **kwargs)
            return s, data.replace(b"CLASS:PRIVATE\r\n", b""), v

        self.cl.request.side_effect = stripped
        with self.assertRaises(Problem) as e:
            self.call("update", obj, plan["confirmation"])
        self.assertEqual(e.exception.code, 5)

    def test_invalid_addresses(self):
        for bad in (
            ["bad"],
            ["a@example.org", "A@example.org"],
            ["owner@example.org"],
            ["a@example.org?bcc=x"],
            ["a@example.org\r\nX:1"],
            [],
        ):
            with self.assertRaises(Problem):
                self.call("create", dict(self.obj, attendees=bad))
        self.assertFalse(self.writes)

    def test_binding(self):
        token = self.call("create", self.obj)["confirmation"]
        with self.assertRaises(Problem):
            self.call("create", dict(self.obj, attendees=["new@example.org"]), token)
        with self.assertRaises(Problem):
            self.call("create", dict(self.obj, organizer="other@example.org"))
        self.cl.p["read_only"] = True
        with self.assertRaises(Problem):
            self.call("create", self.obj, token)
        self.assertFalse(self.writes)

    def test_stale(self):
        self.create()
        obj = {"uid": self.uid}
        token = self.call("cancel", obj)["confirmation"]
        self.version = '"2"'
        with self.assertRaises(Problem):
            self.call("cancel", obj, token)
        self.version = '"1"'
        self.reply = 412
        with self.assertRaises(Problem) as e:
            self.call("cancel", obj, token)
        self.assertEqual(e.exception.code, 4)
        self.assertEqual(len(self.writes), 2)

    def test_unknown(self):
        self.reply = None
        plan = self.call("create", self.obj)
        with self.assertRaises(Problem) as e:
            self.call("create", self.obj, plan["confirmation"])
        self.assertEqual(e.exception.code, 5)
        self.assertEqual(len(self.writes), 1)

    def test_denied(self):
        self.create()
        old = self.data
        for line in (b"RRULE:FREQ=DAILY", b"ATTACH:https://example.org/a"):
            self.data = old.replace(b"END:VEVENT", line + b"\r\nEND:VEVENT")
            with self.assertRaises(Problem):
                self.call("cancel", dict(uid=self.uid))
        self.data = old.replace(b"owner@example.org", b"other@example.org")
        with self.assertRaises(Problem):
            self.call("cancel", dict(uid=self.uid))

    def test_cli_guards(self):
        for cmd in [
            "meeting create --input -",
            "meeting cancel --input - --role actuals",
            "meeting status --confirm-notifications",
            "meeting create --profile demo --confirm --input -",
        ]:
            with self.assertRaises(Problem):
                run(parser().parse_args(cmd.split()))
