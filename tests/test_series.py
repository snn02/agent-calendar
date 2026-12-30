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
        self.assertNotIn(b"RANGE=THISANDFUTURE", self.data)
        self.assertEqual(self.data.count(b"RECURRENCE-ID"), 4)
        self.change("future", 25)
        self.assertEqual(self.hours(), [9, 12])
        self.assertEqual(self.writes[-1], ("PUT", {"If-Match": self.version}))

    def test_exact_only_recipient(self):
        # A recipient service that expands RRULE but only applies exact overrides.
        from agent_calendar.events import parse
        self.obj["recurrence"] = dict(frequency="WEEKLY", count=4)
        self.create()
        self.change("instance", 18, 12)
        self.change("future", 25, 14)
        copy = parse(self.data)
        for event in copy.walk("VEVENT"):
            if "RECURRENCE-ID" in event:
                event["RECURRENCE-ID"].params.pop("RANGE", None)
        rows = expand(copy.to_ical(), datetime(2027, 1, 1, tzinfo=UTC),
                      datetime(2027, 2, 8, tzinfo=UTC), UTC)
        self.assertEqual([r["start"].hour for r in sorted(rows, key=lambda e: e["start"])],
                         [9, 12, 14, 14])
        self.assertEqual(len({r["recurrence_id"] for r in rows}), 4)
        self.assertEqual({r["uid"] for r in rows}, {self.uid})
        self.assertEqual(len(self.writes), 3)
        self.change("series")
        self.assertIsNone(self.data)

    def test_move_future_twice_keeps_detached_dates(self):
        self.start(exdate=["2027-02-01T09:00:00Z"], rdate=["2027-02-10T09:00:00Z"])
        self.change("future", 18, 12)
        self.change("instance", 25, 16)
        obj = dict(uid=self.uid, scope="future", recurrence_id="2027-01-18T09:00:00Z",
                   changes=dict(start="2027-01-18T14:00:00Z", end="2027-01-18T15:00:00Z"))
        plan = self.call("update", obj)
        self.assertEqual(plan["strategy"], "explicit_instances")
        self.assertEqual([d.day for d in plan["affected"]], [18, 8, 10])
        self.assertEqual([d.day for d in plan["preserved"]], [25])
        self.call("update", obj, plan["confirmation"])
        self.assertEqual(self.hours(), [9, 14, 16, 14, 14])
        self.assertEqual(len({r["recurrence_id"] for r in self.rows()}), 5)

    def test_future_rejects_unbounded_or_oversized_without_put(self):
        self.obj.update(recurrence=dict(frequency="WEEKLY"))
        self.create()
        with self.assertRaises(Problem):
            self.change("future", 18, 14)
        self.data = self.data.replace(b"FREQ=WEEKLY", b"FREQ=WEEKLY;COUNT=102")
        with self.assertRaises(Problem):
            self.change("future", 18, 14)
        self.assertEqual(len(self.writes), 1)

    def test_future_local_clock_across_dst(self):
        self.obj.update(start="2027-03-14T09:00:00+01:00", end="2027-03-14T10:00:00+01:00",
                        recurrence=dict(frequency="WEEKLY", timezone="Europe/Berlin",
                                        until="2027-04-04T09:00:00+02:00"))
        self.create()
        obj = dict(uid=self.uid, scope="future", recurrence_id="2027-03-21T09:00:00+01:00",
                   changes=dict(start="2027-03-21T12:00:00+01:00", end="2027-03-21T12:30:00+01:00"))
        plan = self.call("update", obj)
        self.assertEqual(len(plan["affected"]), 3)
        self.call("update", obj, plan["confirmation"])
        rows = expand(self.data, datetime(2027, 3, 1, tzinfo=UTC),
                      datetime(2027, 5, 1, tzinfo=UTC), UTC)
        self.assertEqual([r["start"].hour for r in sorted(rows, key=lambda e: e["start"])],
                         [8, 11, 10, 10])

    def test_future_missing_last_override_fails_verification(self):
        from agent_calendar.events import parse
        self.start()
        server = self.cl.request.side_effect

        def drop_last(method, *args, **kwargs):
            result = server(method, *args, **kwargs)
            if method == "PUT":
                cal = parse(self.data)
                cal.subcomponents.pop()
                self.data = cal.to_ical()
            return result

        self.cl.request.side_effect = drop_last
        with self.assertRaises(Problem) as ex:
            self.change("future", 18, 14)
        self.assertEqual(ex.exception.code, 5)
        self.assertEqual(len(self.writes), 2)

    def test_future_size_limit_before_put(self):
        from unittest.mock import patch
        self.start()
        with patch("agent_calendar.series.MAX_RESOURCE", len(self.data) + 10):
            with self.assertRaises(Problem):
                self.change("future", 18, 12)
        self.assertEqual(len(self.writes), 1)

    def test_future_metadata_loss_is_unverified(self):
        from agent_calendar.events import parse
        from agent_calendar.series import FUTURE
        self.start()
        server = self.cl.request.side_effect

        def strip_marker(method, *args, **kwargs):
            result = server(method, *args, **kwargs)
            if method == "PUT":
                cal = parse(self.data)
                for event in cal.walk("VEVENT"):
                    event.pop(FUTURE, None)
                self.data = cal.to_ical()
            return result

        self.cl.request.side_effect = strip_marker
        with self.assertRaises(Problem) as ex:
            self.change("future", 18, 14)
        self.assertEqual(ex.exception.code, 5)
        self.assertEqual(len(self.writes), 2)
        self.assertEqual(self.hours(), [9, 14, 14, 14, 14])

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
