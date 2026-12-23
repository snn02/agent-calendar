import unittest
from unittest.mock import Mock
from datetime import UTC
from agent_calendar.events import draft, parse
from agent_calendar.changes import validate, change
from agent_calendar import Problem


class ChangeTests(unittest.TestCase):
    def setUp(self):
        data, self.row = draft(
            dict(
                key="one",
                summary="План",
                location="Office",
                start="2027-01-11",
                end="2027-01-12",
            ),
            UTC,
        )
        self.data = data.replace(b"END:VEVENT", b"X-CUSTOM:keep\r\nEND:VEVENT")
        self.client = Mock()
        self.client.lookup.return_value = ("/own/test.ics", parse(self.data), '"v1"')
        self.obj = dict(uid=self.row["uid"], etag='"v1"')

    def apply(self, cmd, confirm=True, **changes):
        obj = dict(self.obj)
        if changes:
            obj["changes"] = changes
        validate(cmd, obj, confirm)
        return change(self.client, "/own/", cmd, obj, confirm, UTC)

    def test_preview(self):
        del self.obj["etag"]
        preview = self.apply("update", False, summary="Новое")
        self.assertEqual(preview["etag"], '"v1"')
        self.assertEqual(preview["before"]["summary"], "План")
        self.assertEqual(preview["after"]["summary"], "Новое")
        with self.assertRaises(Problem):
            self.apply("update", summary="Новое")
        self.client.request.assert_not_called()

    def test_update(self):
        def echo(method, url, payload=None, **headers):
            if method == "PUT":
                self.assertEqual(headers, {"If-Match": '"v1"'})
                self.saved = payload
                return 204, b"", None
            return 200, self.saved, '"v2"'

        self.client.request.side_effect = echo
        result = self.apply("update", color="gold", description="Новая строка\nВторая")
        self.assertTrue(result["verified"])
        self.assertIn(b"X-CUSTOM:keep", self.saved)
        self.assertEqual(result["event"]["location"], "Office")

    def test_move(self):
        response = self.apply(
            "move",
            False,
            start="2027-01-12T10:00:00+03:00",
            end="2027-01-12T11:00:00+03:00",
        )
        self.assertEqual(response["after"]["start"].hour, 7)
        self.assertEqual(response["after"]["uid"], self.row["uid"])
        with self.assertRaises(Problem):
            self.apply("move", start="2027-01-12", end="2027-01-11")

    def test_delete_requires_absence(self):
        self.client.request.side_effect = [(204, b"", None), (404, b"", None)]
        self.client.lookup.side_effect = [self.client.lookup.return_value, None]
        self.assertTrue(self.apply("delete")["verified"])
        self.assertEqual(
            self.client.request.call_args_list[0].kwargs, {"If-Match": '"v1"'}
        )

    def test_stale_and_weak(self):
        for etag in ("*", 'W/"v1"', '"v0"', '"v1"\r\nX: bad'):
            self.obj["etag"] = etag
            with self.assertRaises(Problem):
                self.apply("delete")
        self.client.request.assert_not_called()

    def test_series_and_guests(self):
        for key in (
            b"RRULE:FREQ=DAILY",
            b"ATTENDEE:mailto:demo@example.org",
            b"ORGANIZER:mailto:demo@example.org",
        ):
            self.client.lookup.return_value = (
                "/own/a",
                parse(self.data.replace(b"END:VEVENT", key + b"\r\nEND:VEVENT")),
                '"v1"',
            )
            with self.assertRaises(Problem):
                self.apply("delete")
        self.client.request.assert_not_called()

    def test_conflict_timeout_missing_verification(self):
        for replies, code in [
            ([(412, b"", None)], 4),
            ([TimeoutError("secret")], 5),
            ([(204, b"", None), (200, self.data, None)], 5),
        ]:
            self.client.request.reset_mock()
            self.client.request.side_effect = replies
            with self.assertRaises(Problem) as ex:
                self.apply("delete")
            self.assertEqual(ex.exception.code, code)
            self.assertNotIn("secret", str(ex.exception))
            self.assertEqual(
                sum(
                    call.args[0] == "DELETE"
                    for call in self.client.request.call_args_list
                ),
                1,
            )

    def test_multiple_categories(self):
        data = self.data.replace(b"X-CUSTOM:keep", b"CATEGORIES:work,second")
        self.client.lookup.return_value = ("/own/test.ics", parse(data), '"v1"')
        with self.assertRaises(Problem):
            self.apply("update", category="new")
        self.client.request.assert_not_called()

    def test_loss_of_private_flag(self):
        data = self.data.replace(b"X-CUSTOM:keep", b"CLASS:PRIVATE")
        self.client.lookup.return_value = ("/own/test.ics", parse(data), '"v1"')

        def strip(method, url, payload=None, **headers):
            if method == "PUT":
                self.saved = payload.replace(b"CLASS:PRIVATE\r\n", b"")
                return 204, b"", None
            return 200, self.saved, '"v2"'

        self.client.request.side_effect = strip
        with self.assertRaises(Problem) as ex:
            self.apply("update", summary="B")
        self.assertEqual(ex.exception.code, 5)

    def test_transparency_independent_of_status(self):
        data = self.data.replace(
            b"X-CUSTOM:keep", b"STATUS:CANCELLED\r\nTRANSP;X-CUSTOM=keep:OPAQUE"
        )
        self.client.lookup.return_value = ("/own/test.ics", parse(data), '"v1"')
        preview = self.apply("update", False, transparent=True)
        self.assertFalse(preview["before"]["transparent"])
        self.assertTrue(preview["after"]["transparent"])

        event = self.client.lookup.return_value[1].walk("VEVENT")[0]
        self.assertEqual(event["TRANSP"].params["X-CUSTOM"], "keep")
