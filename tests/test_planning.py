import unittest
from unittest.mock import Mock, patch
from datetime import datetime, UTC, timedelta
from agent_calendar.__main__ import run, parser
from agent_calendar.schedule import conflicts
from agent_calendar import Problem

BASE = datetime(2099, 1, 12, tzinfo=UTC)


def row(start, end, uid="one", busy=True):
    return dict(
        uid=uid,
        profile="demo",
        busy=busy,
        start=BASE + timedelta(minutes=start),
        end=BASE + timedelta(minutes=end),
        summary="Private",
    )


class Planning(unittest.TestCase):
    def test_pairs(self):
        rows = [
            row(0, 30),
            row(30, 40),
            row(5, 9, "two"),
            row(8, 12, "three"),
            row(8, 12, "four", False),
        ]
        result = conflicts(rows, BASE + timedelta(minutes=7), BASE + timedelta(days=1))
        self.assertEqual(len(result), 3)
        self.assertNotIn("Private", str(result))
        self.assertEqual(result[0]["start"], BASE + timedelta(minutes=7))

    def setUp(self):
        self.owner = Mock()
        self.owner.own.return_value = "/a/"
        self.owner.read.return_value = [row(480, 540)]
        self.other = Mock()
        self.other.own.return_value = "/b/"
        self.other.read.return_value = [row(600, 660)]
        self.options = " --profile demo --also other --from 2099-01-12 --to 2099-01-13 --hours 09:00-14:00 --buffer-before 10 --buffer-after 15 --exclude 12:00-13:00 --minutes 30"

    def call(self, cmd):
        with (
            patch(
                "agent_calendar.__main__.profile",
                return_value=dict(timezone="UTC", aliases={}),
            ),
            patch(
                "agent_calendar.__main__.Client", side_effect=[self.owner, self.other]
            ),
            patch(
                "agent_calendar.__main__.payload",
                return_value=dict(key="test", summary="Demo"),
            ),
        ):
            return run(parser().parse_args(cmd.split()))[0]

    def test_free_book(self):
        slots = self.call("free" + self.options)["free"]
        self.assertEqual([x["minutes"] for x in slots], [35, 45, 60])
        preview = self.call("book" + self.options + " --input -")
        self.assertEqual(slots[0]["start"], preview["event"]["start"])
        self.assertEqual(preview["profiles"], ["demo", "other"])
        self.other.read.return_value = [row(540, 600)]
        with patch("agent_calendar.__main__.create") as write:
            with self.assertRaises(Problem):
                self.call(
                    "book"
                    + self.options
                    + " --input - --confirm --at "
                    + slots[0]["start"].isoformat()
                )
            write.assert_not_called()

    def test_boundary_and_exclusion(self):
        slots = self.call(
            "free"
            + self.options
            + " --exclude 2099-01-12T11:00:00Z/2099-01-12T12:00:00Z"
        )["free"]
        self.assertEqual(len(slots), 2)
        self.assertEqual(
            self.owner.read.call_args.args[1], BASE - timedelta(minutes=15)
        )
        self.assertEqual(
            self.owner.read.call_args.args[2], BASE + timedelta(days=1, minutes=10)
        )

    def test_cross_profile_conflicts(self):
        self.other.read.return_value = [row(510, 570)]
        result = self.call(
            "conflicts --profile demo --also other --from 2099-01-12 --to 2099-01-13"
        )
        self.assertEqual(
            {e["profile"] for e in result["conflicts"][0]["events"]}, {"demo", "other"}
        )

    def test_unavailable(self):
        self.other.read.side_effect = Problem("denied", 3)
        with self.assertRaises(Problem):
            self.call("free" + self.options)

    def test_same_calendar_implicit_https_port(self):
        from urllib.parse import urlsplit

        self.owner.base = urlsplit("https://example.org")
        self.other.base = urlsplit("https://example.org:443")
        self.other.own.return_value = "/a/"
        with self.assertRaises(Problem):
            self.call(
                "conflicts --profile demo --also other --from 2099-01-12 --to 2099-01-13"
            )

    def test_ambiguous_daily_break(self):
        from agent_calendar.schedule import excluded
        from zoneinfo import ZoneInfo

        start = datetime(2027, 11, 7, 4, tzinfo=UTC)
        with self.assertRaises(Problem):
            list(
                excluded(
                    ["01:00-01:30"],
                    start,
                    start + timedelta(hours=5),
                    ZoneInfo("America/New_York"),
                )
            )
