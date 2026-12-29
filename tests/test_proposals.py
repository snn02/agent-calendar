from unittest import TestCase
from unittest.mock import Mock, patch
from email.parser import BytesParser
from email.policy import default
from datetime import datetime, UTC
from pathlib import Path
from tempfile import TemporaryDirectory
import json

from icalendar import Calendar
from agent_calendar import Problem, proposals as p
from agent_calendar.__main__ import run, parser
from test_meetings import fixture

DATA = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:series
SUMMARY:Meeting
DESCRIPTION:private
SEQUENCE:3
DTSTAMP:20300101T090000Z
DTSTART;TZID=Europe/Moscow:20300107T120000
DTEND;TZID=Europe/Moscow:20300107T130000
RRULE:FREQ=WEEKLY;COUNT=4
EXDATE;TZID=Europe/Moscow:20300121T120000
ORGANIZER:mailto:org@example.org
ATTENDEE;PARTSTAT=ACCEPTED:mailto:owner@example.org
ATTENDEE:mailto:other@example.org
END:VEVENT
END:VCALENDAR
"""
EXCEPTION = """BEGIN:VEVENT
UID:series
RECURRENCE-ID;TZID=Europe/Moscow:20300114T120000
SUMMARY:Moved
SEQUENCE:4
DTSTART:20300116T090000Z
DTEND:20300116T100000Z
ORGANIZER:mailto:org@example.org
ATTENDEE:mailto:owner@example.org
END:VEVENT
"""
ARGS = dict(uid="series", recurrence_id="2030-01-14T12:00:00+03:00",
            start="2030-01-14T16:00:00+03:00", end="2030-01-14T17:00:00+03:00",
            organizer="org@example.org", mail_account="work", comment="Later?")
MAIL = dict(account="owner@example.org", credential_target="demo",
            smtp=dict(server="mail.example.org", port=465))


class Counter(TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(p, "folder", return_value=self.home))
        self.enterContext(patch("agent_calendar.invitations.root", return_value=self.home / "profiles"))
        self.local = self.home / "agent-mail" / "accounts" / "work.json"
        self.local.parent.mkdir(parents=True)
        self.local.write_text(json.dumps(MAIL))
        self.cl = fixture()
        self.cl.p.update(calendar_name="Me", aliases={}, timezone="UTC")
        self.cl.discover = Mock(return_value=[dict(name="Me", path="/events/")])
        self.cl.lookup = Mock()
        self.event(DATA)
        self.smtp = self.enterContext(patch.object(p.smtplib, "SMTP_SSL"))
        self.auth = self.enterContext(patch.object(
            p, "credentials", return_value=(MAIL["account"], "fake")))
        self.server = self.smtp.return_value
        self.server.login.return_value = (235, b"")
        for method in (self.server.mail, self.server.rcpt, self.server.data):
            method.return_value = (250, b"receipt")

    def event(self, data, tag='"1"'):
        self.cal = Calendar.from_ical(data)
        self.cl.lookup.return_value = ("/events/test.ics", self.cal, tag)

    def call(self, body=ARGS, confirmed=False):
        cmd = "meeting propose --profile demo --input -"
        if confirmed:
            cmd += " --confirm-notifications"
        with (
            patch("agent_calendar.__main__.Client", return_value=self.cl),
            patch("agent_calendar.__main__.profile", return_value=self.cl.p),
            patch("agent_calendar.__main__.payload", return_value=body),
        ):
            return run(parser().parse_args(cmd.split()))[0]

    def ready(self):
        return dict(ARGS, confirmation=self.call()["confirmation"])

    def outgoing(self):
        message = BytesParser(policy=default).parsebytes(self.server.data.call_args.args[0])
        self.assertEqual(message.get_content_type(), "text/calendar")
        self.assertEqual(message.get_param("method"), "COUNTER")
        self.assertEqual(str(message["To"]), ARGS["organizer"])
        self.assertEqual(str(message["From"]), MAIL["account"])
        raw = message.get_payload(decode=True)
        for word in (b"private", b"other@", b"RRULE", b"EXDATE", b"RANGE", b"VALARM"):
            self.assertNotIn(word, raw)
        cal = Calendar.from_ical(raw)
        self.assertEqual(cal["METHOD"], "COUNTER")
        item, = cal.walk("VEVENT")
        return item

    def test_single_counter(self):
        self.event("\n".join(line for line in DATA.splitlines()
                             if not line.startswith(("RRULE", "EXDATE"))))
        body = {k: v for k, v in ARGS.items() if k != "recurrence_id"}
        preview = self.call(body)
        self.assertIsNone(preview["recurrence_id"])
        self.call(dict(body, confirmation=preview["confirmation"]), True)
        self.assertNotIn("RECURRENCE-ID", self.outgoing())

    def test_preview_confirm_once(self):
        original = self.cal.to_ical()
        preview = self.call()
        self.assertTrue(preview["preview"])
        self.assertFalse(preview["sent"])
        self.smtp.assert_not_called()
        self.auth.assert_not_called()
        body = dict(ARGS, confirmation=preview["confirmation"])
        result = self.call(body, True)
        self.assertEqual(result["smtp_code"], 250)
        self.assertTrue(result["smtp_accepted"])
        self.assertEqual(result["delivery"], "unconfirmed")
        self.assertFalse(result["calendar_changed"])
        self.server.rcpt.assert_called_once_with(ARGS["organizer"])
        item = self.outgoing()
        self.assertEqual(item["UID"], ARGS["uid"])
        self.assertEqual(item["SEQUENCE"], 3)
        self.assertEqual(item.decoded("RECURRENCE-ID"), p.moment(ARGS["recurrence_id"]))
        self.assertEqual(item.start, p.moment(ARGS["start"]))
        self.assertEqual(item.end, p.moment(ARGS["end"]))
        self.assertEqual(item["ATTENDEE"], "mailto:" + MAIL["account"])
        self.assertEqual(self.cal.to_ical(), original)
        with self.assertRaises(Problem):
            self.call(body, True)
        self.server.data.assert_called_once()
        self.cl.request.assert_not_called()

    def test_detached(self):
        self.event(DATA.replace("END:VCALENDAR", EXCEPTION + "END:VCALENDAR"))
        plan = self.call()
        self.assertEqual(plan["original_start"], datetime(2030, 1, 16, 9, tzinfo=UTC))
        self.assertEqual(plan["sequence"], 4)
        self.call(self.ready(), True)
        item = self.outgoing()
        self.assertEqual(item.decoded("RECURRENCE-ID"), p.moment(ARGS["recurrence_id"]))
        self.assertEqual(item["SEQUENCE"], 4)
        with self.assertRaises(Problem):
            self.call(dict(ARGS, recurrence_id="2030-01-16T09:00:00Z"))

    def test_utc(self):
        self.event(DATA.replace(";TZID=Europe/Moscow:", ":").replace("120000\n", "090000Z\n")
                   .replace("130000\n", "100000Z\n"))
        self.call(self.ready(), True)
        self.assertEqual(self.outgoing().decoded("RECURRENCE-ID"), p.moment(ARGS["recurrence_id"]))

    def test_invalid_scope(self):
        for change in (
            dict(recurrence_id="2030-01-21T09:00:00Z"), dict(recurrence_id="2030-01-14"),
            dict(recurrence_id="2030-01-14T09:00:00"), dict(recurrence_id="2030-01-14T09:01:00Z"),
            dict(uid="other"), dict(organizer="stranger@example.org"), dict(mail_account="../evil"),
            dict(comment="No\nheader"), dict(start=ARGS["end"]), dict(scope="series"),
        ):
            with self.subTest(change=change), self.assertRaises(Problem):
                self.call(dict(ARGS, **change))
        for value in ("uid", "recurrence_id", "organizer", "mail_account"):
            with self.assertRaises(Problem):
                self.call({k:v for k,v in ARGS.items() if k != value})
        self.smtp.assert_not_called()

    def test_reject_calendar(self):
        for data in (
            DATA.replace("RRULE:FREQ=WEEKLY;COUNT=4\n", ""),
            DATA.replace("SEQUENCE:3", "STATUS:CANCELLED"),
            DATA.replace("owner@", "unknown@"),
            DATA.replace("PARTSTAT=ACCEPTED", "PARTSTAT=DELEGATED"),
            DATA.replace("END:VCALENDAR", EXCEPTION * 2 + "END:VCALENDAR"),
            DATA.replace("END:VCALENDAR", EXCEPTION.replace("SUMMARY:Moved", "STATUS:CANCELLED") + "END:VCALENDAR"),
            DATA.replace("END:VCALENDAR", EXCEPTION.replace("RECURRENCE-ID;", "RECURRENCE-ID;RANGE=THISANDFUTURE;") + "END:VCALENDAR"),
        ):
            self.event(data)
            with self.assertRaises(Problem):
                self.call()
        self.event(DATA, 'W/"weak"')
        with self.assertRaises(Problem):
            self.call()
        self.smtp.assert_not_called()

    def test_confirmation(self):
        body = self.ready()
        for change in (dict(comment="changed"), dict(start="2030-01-14T15:00:00+03:00"),
                       dict(confirmation="wrong")):
            with self.assertRaises(Problem):
                self.call(dict(body, **change), True)
        with self.assertRaises(Problem):
            self.call(ARGS, True)
        self.local.write_text(json.dumps(dict(MAIL, credential_target="other")))
        with self.assertRaises(Problem):
            self.call(body, True)
        self.local.write_text(json.dumps(MAIL))
        self.event(DATA, '"other"')
        with self.assertRaises(Problem):
            self.call(body, True)
        self.smtp.assert_not_called()

    def test_identity_and_modes(self):
        for opts in (dict(mode="read-only"), dict(mode="drafts"), dict(policy={}),
                     dict(account="somebody@example.org")):
            self.local.write_text(json.dumps(dict(MAIL, **opts)))
            with self.assertRaises(Problem):
                self.call()
        self.local.write_text(json.dumps(MAIL))
        self.cl.p["read_only"] = True
        with self.assertRaises(Problem):
            self.call()
        self.cl.p["read_only"] = False
        self.auth.return_value = ("other@example.org", "fake")
        with self.assertRaises(Problem):
            self.call(self.ready(), True)
        self.smtp.assert_not_called()

    def test_ambiguous_participant(self):
        for param in ("PARTSTAT=DELEGATED,ACCEPTED", "PARTSTAT=UNKNOWN",
                      "SCHEDULE-AGENT=NONE,SERVER", "SCHEDULE-AGENT=OTHER"):
            self.event(DATA.replace("PARTSTAT=ACCEPTED", param))
            with self.subTest(param=param), self.assertRaises(Problem):
                self.call()
        self.smtp.assert_not_called()

    def test_repeated_parameters_in_fetched_resource(self):
        from xml.etree.ElementTree import Element
        from agent_calendar.dav import C

        del self.cl.lookup
        field = Element("data")
        field.text = DATA
        self.cl.query = Mock(return_value=[("/events/test.ics", {C + "calendar-data": field})])
        # REPORT can be benign while the resource fetched for confirmation differs.
        self.cl.request.return_value = (200, DATA.encode(), '"1"')
        approved = self.ready()
        for param in ("PARTSTAT=DELEGATED;partstat=ACCEPTED",
                      "SCHEDULE-AGENT=NONE;SCHEDULE-\r\n AGENT=SERVER"):
            raw = DATA.replace("PARTSTAT=ACCEPTED", param).encode()
            self.cl.request.return_value = (200, raw, '"1"')
            with self.subTest(param=param), self.assertRaises(Problem):
                self.call(approved, True)
        self.smtp.assert_not_called()

    def test_require_exact_series_times(self):
        for field in ("RDATE;VALUE=DATE:20300114", "RDATE;TZID=Bad/Time:20300114T120000",
                      "RDATE:20300114T090000", "EXDATE;VALUE=DATE:20300114",
                      "EXDATE:20300114T090000", "DTEND:20300107T130000"):
            if field.startswith("RDATE"):
                raw = DATA.replace("RRULE:FREQ=WEEKLY;COUNT=4", field)
            elif field.startswith("EXDATE"):
                raw = DATA.replace("EXDATE;TZID=Europe/Moscow:20300121T120000", field)
            else:
                raw = DATA.replace("DTEND;TZID=Europe/Moscow:20300107T130000", field)
            self.event(raw)
            rid = "2030-01-14T00:00:00+03:00" if field.startswith("RDATE;VALUE") else ARGS["recurrence_id"]
            with self.subTest(field=field), self.assertRaises(Problem):
                self.call(dict(ARGS, recurrence_id=rid))
        self.smtp.assert_not_called()

    def test_explicit_zoned_date(self):
        self.event(DATA.replace("RRULE:FREQ=WEEKLY;COUNT=4", "RDATE;TZID=Europe/Moscow:20300114T120000"))
        self.assertTrue(self.call()["preview"])
        self.smtp.assert_not_called()

    def test_ambiguous_status(self):
        for state in ("STATUS:CANCELLED\nSTATUS:CONFIRMED", "STATUS:UNKNOWN"):
            for data in (
                DATA.replace("SEQUENCE:3", state),
                DATA.replace("END:VCALENDAR", EXCEPTION.replace("SUMMARY:Moved", state)
                             + "END:VCALENDAR"),
            ):
                self.event(data)
                with self.assertRaises(Problem):
                    self.call()
        self.smtp.assert_not_called()

    def test_no_forwarding(self):
        self.server.rcpt.return_value = (251, b"forwarded")
        with patch.object(p, "reserve") as reserve:
            with self.assertRaises(Problem):
                self.call(self.ready(), True)
            reserve.assert_not_called()
        self.server.data.assert_not_called()

    def test_smtp_credential_and_comment_binding(self):
        profile = dict(MAIL, mode="full", credential_targets={"smtp": "smtp-only"})
        del profile["credential_target"]
        self.local.write_text(json.dumps(profile))
        request = dict(ARGS, comment="Можно начать позже?")
        body = dict(request, confirmation=self.call(request)["confirmation"])
        self.call(body, True)
        self.auth.assert_called_once_with({"credential_target": "smtp-only"})
        self.assertEqual(self.outgoing()["COMMENT"], request["comment"])
        self.assertTrue(self.smtp.call_args.kwargs["context"].check_hostname)

    def test_no_retry_after_unknown_when_etag_changes(self):
        self.server.data.return_value = (252, b"private")
        with self.assertRaises(Problem) as failure:
            self.call(self.ready(), True)
        self.assertEqual(failure.exception.code, 5)
        self.event(DATA, '"refreshed"')
        with self.assertRaises(Problem):
            self.call(self.ready(), True)
        self.server.data.assert_called_once()

    def test_recipient_rejected(self):
        self.server.rcpt.return_value = (550, b"private")
        with self.assertRaises(Problem) as failure:
            self.call(self.ready(), True)
        self.assertNotIn("private", str(failure.exception))
        self.server.data.assert_not_called()

    def test_data_rejected(self):
        self.server.data.return_value = (554, b"private")
        with self.assertRaises(Problem) as failure:
            self.call(self.ready(), True)
        self.assertEqual(failure.exception.code, 4)
        self.assertNotIn("private", str(failure.exception))

    def test_early_reply_is_not_final_success(self):
        self.server.data.side_effect = p.smtplib.SMTPDataError(250, b"private")
        with self.assertRaises(Problem) as failure:
            self.call(self.ready(), True)
        self.assertEqual(failure.exception.code, 5)
        self.server.data.assert_called_once()

    def test_timeout(self):
        body = self.ready()
        self.server.data.side_effect = TimeoutError("private")
        with self.assertRaises(Problem) as failure:
            self.call(body, True)
        self.assertEqual(failure.exception.code, 5)
        with self.assertRaises(Problem):
            self.call(body, True)
        self.server.data.assert_called_once()
        self.cl.request.assert_not_called()
