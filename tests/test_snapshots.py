from unittest import TestCase
from unittest.mock import patch, Mock
from tempfile import TemporaryDirectory
from pathlib import Path
from datetime import datetime, UTC, timedelta
from zoneinfo import ZoneInfo
from agent_calendar import Problem, snapshots
from agent_calendar.__main__ import parser


class Snapshots(TestCase):
    def setUp(self):
        d = self.enterContext(TemporaryDirectory())
        self.enterContext(
            patch("agent_calendar.snapshots.root", return_value=Path(d) / "profiles")
        )
        self.cl = Mock()
        self.cl.p = dict(
            url="https://example.org/", calendar_name="Test", credential_target="test"
        )
        self.cl.user = "test"
        self.t = datetime(2027, 1, 1, 10, tzinfo=UTC)
        self.row = dict(
            start=self.t,
            end=self.t + timedelta(hours=1),
            uid="unique-sensitive-id",
            summary="private-text",
            busy=True,
        )
        self.cl.read.return_value = [self.row]
        self.create = "snapshot create --from 2027-01-01 --to 2027-01-02"

    def call(self, op):
        args = parser().parse_args((op + " --profile demo").split())
        return snapshots.execute(args, self.cl, "/a/", ZoneInfo("UTC"))

    def test_roundtrip(self):
        self.assertTrue(self.call(self.create)["preview"])
        self.assertFalse(snapshots.folder().exists())
        key = self.call(self.create + " --confirm")["id"]
        data = snapshots.target(key).read_bytes()
        self.assertNotIn(b"unique-sensitive-id", data)
        self.assertNotIn(b"private-text", snapshots.protect(data, decrypt=True))
        self.assertEqual(len(self.call("snapshot list")["snapshots"]), 1)
        self.assertFalse(self.call("changes --id " + key)["changed"])
        self.cl.read.return_value = [
            dict(self.row, summary="other"),
            dict(self.row, uid="second"),
        ]
        diff = self.call("changes --id " + key)
        self.assertEqual(len(diff["new_conflicts"]), 1)
        self.assertEqual(len(diff["changed"]), 1)
        self.assertEqual(len(diff["appeared"]), 1)
        self.cl.read.return_value = []
        self.assertEqual(len(self.call("changes --id " + key)["left_period"]), 1)
        self.assertEqual(self.call("snapshot delete --id " + key)["delete"], key)
        self.assertTrue(
            self.call("snapshot delete --id " + key + " --confirm")["verified"]
        )

    def test_source_and_ttl(self):
        key = self.call(self.create + " --confirm")["id"]
        self.cl.user = "different"
        with self.assertRaises(Problem):
            self.call("changes --id " + key)
        with self.assertRaises(Problem):
            self.call(self.create + " --ttl-days 0 --confirm")
        with self.assertRaises(Problem):
            snapshots.target("../other")
        snapshots.prune(datetime.now(UTC) + timedelta(days=8))
        self.assertFalse(snapshots.target(key).exists())

    def test_cleanup_before_network(self):
        from agent_calendar.__main__ import run

        key = self.call(self.create + " --confirm")["id"]
        record = snapshots.load(key)
        record["expires"] = "2020-01-01T00:00:00+00:00"
        snapshots.target(key).write_bytes(
            snapshots.protect(__import__("json").dumps(record).encode())
        )
        with (
            patch("agent_calendar.__main__.configured", side_effect=Problem("missing")),
            self.assertRaises(Problem),
        ):
            run(parser().parse_args(["snapshot", "list"]))
        self.assertFalse(snapshots.target(key).exists())

    def test_partial(self):
        key = self.call(self.create + " --confirm")["id"]
        other = self.call(self.create + " --confirm")["id"]
        snapshots.target(other).write_bytes(b"bad")
        result = self.call("snapshot list")
        self.assertFalse(result["complete"])
        self.assertEqual([x["id"] for x in result["snapshots"]], [key])

    def test_corruption(self):
        key = self.call(self.create + " --confirm")["id"]
        snapshots.target(key).write_bytes(b"bad")
        with self.assertRaises(Problem):
            self.call("changes --id " + key)
