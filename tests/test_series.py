from datetime import datetime, UTC
from unittest import TestCase

import test_invitations
from agent_calendar import Problem
from agent_calendar.events import expand
from agent_calendar.meetings import status


class Series(TestCase):
    setUp = test_invitations.Invitations.setUp
    call = test_invitations.Invitations.call
    create = test_invitations.Invitations.create

    def start(self, **params):
        self.obj["recurrence"] = dict(frequency="WEEKLY", count=5, **params)
        self.create()

    def rows(self):
        return expand(self.data, datetime(2027, 1, 1, tzinfo=UTC),
                      datetime(2027, 3, 1, tzinfo=UTC), UTC)

    def hours(self):
        return [r["start"].hour for r in sorted(self.rows(), key=lambda e: e["start"])]

    def change(self, scope, day=None, hour=None):
        obj = dict(uid=self.uid, scope=scope)
        if day:
            obj["recurrence_id"] = f"2027-01-{day}T09:00:00Z"
        op = "cancel"
        if hour:
            op = "update"
            obj["changes"] = dict(
                start=f"2027-01-{day or 11}T{hour}:00:00Z",
                end=f"2027-01-{day or 11}T{hour+1}:00:00Z",
            )
        count = len(self.writes)
        plan = self.call(op, obj)
        self.assertEqual(len(self.writes), count)
        self.assertEqual(plan["scope"], scope)
        self.assertTrue(self.call(op, obj, plan["confirmation"])["verified"])

    def test_move_and_cancel(self):
        self.start()
        self.change("instance", 18, 12)
        self.assertEqual(self.hours(), [9, 12, 9, 9, 9])
        self.assertEqual(len({r["uid"] for r in self.rows()}), 1)
        self.change("instance", 18, 14)
        self.assertEqual(self.hours(), [9, 14, 9, 9, 9])
        self.change("instance", 18)
        self.assertEqual(self.hours(), [9] * 4)
        with self.assertRaises(Problem):
            self.change("instance", 18)
        self.change("series")
        self.assertIsNone(self.data)

    def test_future(self):
        self.start()
        self.change("future", 18, 12)
        self.assertEqual(self.hours(), [9, 12, 12, 12, 12])
        self.assertIn(b"RANGE=THISANDFUTURE", self.data)
        self.change("future", 25)
        self.assertEqual(self.hours(), [9, 12])
        self.assertEqual(self.writes[-1], ("PUT", {"If-Match": self.version}))

    def test_future_identity(self):
        self.start()
        self.change("instance", 25, 14)
        self.change("future", 18, 12)
        self.assertEqual(self.hours(), [9, 12, 14, 12, 12])
        self.assertEqual(len({r["recurrence_id"] for r in self.rows()}), 5)
        self.change("instance", 25)
        self.assertEqual(self.hours(), [9, 12, 12, 12])

    def test_shift_exceptions(self):
        self.start(exdate=["2027-02-01T09:00:00Z"], byday=["MO"])
        self.change("instance", 18, 12)
        self.change("series", hour=11)
        self.assertEqual(self.hours(), [11, 14, 11, 11])
        info = status(self.cl, "/events/", self.uid)["series"]
        self.assertEqual(info["excluded"][0].hour, 11)
        self.assertEqual(info["exceptions"][0]["recurrence_id"].hour, 11)

    def test_refuse_and_conflict(self):
        self.start()
        for scope, day in (("future", 11), ("series", 18), ("instance", 19), ("wrong", 18)):
            with self.assertRaises(Problem):
                self.change(scope, day)
        self.assertEqual(len(self.writes), 1)
        self.reply = 412
        with self.assertRaises(Problem) as ex:
            self.change("future", 18, 12)
        self.assertEqual(ex.exception.code, 4)
        self.assertEqual(self.hours(), [9] * 5)

    def test_truncate_after_last_rule_date(self):
        self.obj["recurrence"] = dict(frequency="WEEKLY", count=2,
                                      rdate=["2027-02-08T09:00:00Z"])
        self.create()
        obj = dict(uid=self.uid, scope="future", recurrence_id="2027-02-08T09:00:00Z")
        token = self.call("cancel", obj)["confirmation"]
        self.call("cancel", obj, token)
        self.assertEqual(self.hours(), [9, 9])

    def test_month_end_and_mistyped_exclusion(self):
        with self.assertRaises(Problem):
            self.start(exdate=["2027-01-18T10:00:00Z"])
        self.assertFalse(self.writes)
        self.obj.update(start="2027-01-31T09:00:00Z", end="2027-01-31T10:00:00Z",
                        recurrence=dict(frequency="MONTHLY", count=3,
                                        exdate=["2027-03-31T09:00:00Z"]))
        self.create()
        with self.assertRaises(Problem):
            self.call("update", dict(uid=self.uid, scope="series",
                      changes=dict(start="2027-02-01T10:00:00Z", end="2027-02-01T11:00:00Z")))
        self.assertEqual(len(self.writes), 1)

    def test_replay_and_unknown(self):
        self.start()
        obj = dict(uid=self.uid, scope="instance", recurrence_id=self.obj["start"])
        token = self.call("cancel", obj)["confirmation"]
        original = self.data
        self.reply = None
        with self.assertRaises(Problem) as ex:
            self.call("cancel", obj, token)
        self.assertEqual(ex.exception.code, 5)
        self.data = original
        with self.assertRaises(Problem) as ex:
            self.call("cancel", obj, token)
        self.assertEqual(ex.exception.code, 4)
        self.assertEqual(len(self.writes), 2)

    def test_future_without_count(self):
        self.obj.update(recurrence=dict(frequency="WEEKLY"),
                        optional=["Demo@example.org"])
        self.create()
        self.change("future", 25)
        self.assertEqual(self.hours(), [9, 9])

    def test_dst_ambiguous_offsets(self):
        for offset in ("+01:00", "+02:00"):
            with self.subTest(offset=offset), self.assertRaises(Problem):
                self.start(timezone="Europe/Berlin",
                           rdate=["2027-10-31T02:30:00" + offset])
        self.assertEqual(self.writes, [])

    def test_dst(self):
        self.obj.update(start="2027-03-21T09:00:00+01:00", end="2027-03-21T10:00:00+01:00")
        self.start(timezone="Europe/Berlin")
        rows = expand(self.data, datetime(2027, 3, 1, tzinfo=UTC),
                      datetime(2027, 4, 1, tzinfo=UTC), UTC)
        self.assertEqual(sorted(r["start"].hour for r in rows), [7, 8])
