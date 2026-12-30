from unittest import TestCase
from unittest.mock import patch, Mock

from agent_calendar import Problem
from agent_calendar.__main__ import run, parser
from agent_calendar.dav import C
from agent_calendar.events import parse, expand
from agent_calendar.meetings import status
from agent_calendar.participation import change
import test_invitations
from test_meetings import href, props


class Participation(TestCase):
    setUp = test_invitations.Invitations.setUp
    call = test_invitations.Invitations.call
    create = test_invitations.Invitations.create

    def send(self, action, obj, token=None):
        value = obj if token is None else dict(obj, confirmation=token)
        return change(self.cl, "/events/", "demo", action, value, token is not None)

    def attendee(self):
        self.cl.pathmap["/user/"][C + "calendar-user-address-set"] = href(
            "mailto:Demo@example.org")
        return dict(uid=self.uid, attendee="Demo@example.org",
                    organizer="owner@example.org", partstat="ACCEPTED")

    def test_reply(self):
        self.create()
        obj = self.attendee()
        for state in ("ACCEPTED", "TENTATIVE", "DECLINED"):
            obj.update(partstat=state)
            plan = self.send("respond", obj)
            self.assertEqual(plan["recipients"], [obj["organizer"]])
            self.assertTrue(self.send("respond", obj, plan["confirmation"])["verified"])
            with self.assertRaises(Problem):
                self.send("respond", obj)
            answers = status(self.cl, "/events/", self.uid)["attendees"]
            self.assertEqual([a["partstat"] for a in answers], [state, "NEEDS-ACTION"])

    def test_roster(self):
        self.create()
        self.data = self.data.replace(b"NEEDS-ACTION", b"ACCEPTED", 1)
        obj = dict(uid=self.uid, optional=["Demo@example.org"], remove=["b@example.org"],
                   required=["new@example.org"])
        plan = self.send("participants", obj)
        self.assertEqual(plan["removed"], obj["remove"])
        self.assertEqual(plan["added"], obj["required"])
        self.assertEqual(len(plan["recipients"]), 3)
        self.assertIn(dict(address="new@example.org", before=None, after="REQ-PARTICIPANT"),
                      plan["roles"])
        self.assertTrue(self.send("participants", obj, plan["confirmation"])["verified"])
        attendees = status(self.cl, "/events/", self.uid)["attendees"]
        self.assertEqual(attendees[0]["partstat"], "ACCEPTED")
        self.assertEqual(attendees[0]["role"], "OPT-PARTICIPANT")
        self.assertEqual(attendees[1]["partstat"], "NEEDS-ACTION")

    def test_reply_refusals(self):
        self.create()
        obj = self.attendee()
        for bad in (dict(organizer="other@example.org"), dict(attendee="b@example.org"),
                    dict(partstat="DELEGATED"), dict(scope="series")):
            with self.assertRaises(Problem):
                self.send("respond", dict(obj, **bad))
        token = self.send("respond", obj)["confirmation"]
        self.version = '"2"'
        with self.assertRaises(Problem):
            self.send("respond", obj, token)
        self.cl.pathmap["/out/"] = props("schedule-outbox", C + "schedule-send-invite")
        with self.assertRaises(Problem):
            self.send("respond", obj)
        self.assertEqual(len(self.writes), 1)

    def test_instance_and_pending(self):
        self.obj.update(recurrence=dict(frequency="WEEKLY", count=3))
        self.create()
        obj = dict(self.attendee(), scope="instance", recurrence_id=self.obj["start"])
        plan = self.send("respond", obj)
        self.send("respond", obj, plan["confirmation"])
        self.assertEqual(len(parse(self.data).walk("VEVENT")), 2)
        info = status(self.cl, "/events/", self.uid)["series"]["exceptions"][0]
        self.assertEqual(info["attendees"][0]["partstat"], "ACCEPTED")
        self.cl.p.update(timezone="UTC", aliases={})
        self.cl.discover = Mock(return_value=[dict(name="Demo", path="/events/")])
        self.cl.read = lambda path, a, b, zone, pending_for: expand(
            self.data, a, b, zone, pending_for=pending_for)
        with (patch("agent_calendar.__main__.Client", return_value=self.cl),
              patch("agent_calendar.__main__.profile", return_value=self.cl.p)):
            command = "meeting pending --profile demo --from 2027-01-01 --to 2027-02-01"
            rows = run(parser().parse_args(command.split()))[0]["items"]
        self.assertEqual([row["start"].day for row in rows], [18, 25])
        self.assertNotIn("example.org", str(rows))
