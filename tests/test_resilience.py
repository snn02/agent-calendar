"""Synthetic DAV traffic only. Exercise the real HTTP parser, no sockets or profiles."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
import logging
import socket
import ssl
import warnings
from unittest import TestCase
from unittest.mock import patch, call

from agent_calendar import Problem
from agent_calendar.__main__ import main, parser, run
from agent_calendar.dav import Client
from agent_calendar.transport import Failure, ReadBudget


PROFILE = dict(url="https://example.org/", path="/demo/", calendar_name="Demo",
               timezone="UTC", aliases={})
PERIOD = " --from 2027-01-11 --to 2027-01-12"
XML = '<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">{}</d:multistatus>'


def row(props, href="/demo/"):
    return (f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{props}</d:prop>"
            "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>")


CAL = row("<d:displayname>Demo</d:displayname><d:resourcetype><c:calendar/>"
          "</d:resourcetype><c:supported-calendar-component-set>"
          '<c:comp name="VEVENT"/></c:supported-calendar-component-set>')
HOME = row("<c:calendar-home-set><d:href>/home/</d:href></c:calendar-home-set>", "/")


def response(body="", status=207, *, extra="", length=None):
    data = body.encode()
    size = len(data) if length is None else length
    return (f"HTTP/1.1 {status} Response\r\nContent-Length: {size}\r\n"
            f"{extra}\r\n").encode() + data


def dav(entries):
    return response(XML.format(entries))


class Wire:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.methods = []
        self.closed = False

    def sendall(self, data):
        if self.closed:
            raise AssertionError("closed wire")
        if b" HTTP/1.1\r\n" in data:
            self.methods.append(data.split(b" ", 1)[0].decode())

    def makefile(self, mode):
        reply = next(self.responses)
        if isinstance(reply, BaseException):
            # Real sockets fail on the first read, after HTTPResponse has opened fp.
            class BrokenStream(io.BytesIO):
                def readline(self, *args):
                    raise reply

            return BrokenStream()
        return io.BytesIO(reply)

    def close(self):
        self.closed = True


class Resilience(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.connections = []
        self.replies = []

        def connect(conn):
            self.connections.append(conn)
            sock = self.replies.pop(0)
            if isinstance(sock, BaseException):
                raise sock
            conn.sock = sock

        stack.enter_context(patch("http.client.HTTPSConnection.connect", connect))
        self.sleep = stack.enter_context(patch("agent_calendar.transport.time.sleep"))
        stack.enter_context(patch("agent_calendar.dav.credentials", return_value=("u", "private")))
        stack.enter_context(patch("agent_calendar.__main__.profile", return_value=PROFILE))

    def invoke(self, command):
        return run(parser().parse_args((command + " --profile demo").split()))[0]

    def test_pinned_display_and_cleanup(self):
        wire = Wire(dav(CAL), dav(""))
        self.replies = [wire]
        result = self.invoke("display" + PERIOD)
        self.assertIn("2027-01-11", result["days"])
        self.assertEqual(wire.methods, ["PROPFIND", "REPORT"])
        self.assertTrue(wire.closed)
        self.assertEqual(len(self.connections), 1)
        ctx = self.connections[0]._context
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertGreaterEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_legacy_and_full_check(self):
        legacy = {key: value for key, value in PROFILE.items() if key != "path"}
        for profile, command, expected in (
            (legacy, "list" + PERIOD, ["PROPFIND", "PROPFIND", "REPORT"]),
            (PROFILE, "check", ["PROPFIND", "PROPFIND"]),
        ):
            wire = Wire(dav(HOME), dav(CAL), dav(""))
            self.replies = [wire]
            with patch("agent_calendar.__main__.profile", return_value=profile):
                self.invoke(command)
            self.assertEqual(wire.methods, expected)
            self.assertTrue(wire.closed)

    def test_reject_substitution(self):
        for entries in (CAL.replace("<d:propstat>", "<d:href>/other/</d:href><d:propstat>"),
                        CAL.replace("<d:prop>", "<d:prop><d:displayname>Other</d:displayname>"),
                        CAL.replace("<d:prop>", "<d:prop><d:resourcetype/>"),
                        CAL.replace("Demo", "Other"), CAL.replace("/demo/", "/other/"),
                        CAL.replace("VEVENT", "VTODO"), CAL.replace("c:calendar/", "d:collection/"),
                        CAL.replace("/demo/", "https://another.example/demo/"), CAL + CAL, ""):
            with self.subTest(entries=entries):
                wire = Wire(dav(entries))
                self.replies = [wire]
                with self.assertRaises(Problem):
                    self.invoke("display" + PERIOD)
                self.assertEqual(wire.methods, ["PROPFIND"])
                self.assertTrue(wire.closed)
        self.sleep.assert_not_called()

    def test_server_close_and_stale_connection(self):
        for clean in (True, False):
            with self.subTest(clean=clean):
                self.sleep.reset_mock()
                first = Wire(response(XML.format(CAL), extra="Connection: close\r\n" if clean else ""),
                             b"")
                second = Wire(dav(""))
                self.replies = [first, second]
                self.invoke("list" + PERIOD)
                self.assertEqual(second.methods, ["REPORT"])
                self.assertTrue(first.closed and second.closed)
                self.assertEqual(self.sleep.call_count, int(not clean))

    def test_retry_after_connect_then_report(self):
        first = Wire(dav(CAL), TimeoutError("private"))
        second = Wire(dav(""))
        self.replies = [TimeoutError(), first, second]
        self.assertEqual(self.invoke("list" + PERIOD)["items"], [])
        self.assertEqual(first.methods, ["PROPFIND", "REPORT"])
        self.assertEqual(second.methods, ["REPORT"])
        self.assertTrue(first.closed and second.closed)
        self.assertEqual(self.sleep.call_args_list, [call(0.25), call(1.0)])

    def test_budget_shared_not_socket(self):
        budget = ReadBudget()
        first = Client(PROFILE, budget=budget)
        second = Client(PROFILE, budget=budget)
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        a = Wire(response(status=200))
        b = Wire(response(status=503))
        self.replies = [TimeoutError(), TimeoutError(), a, b]
        first.request("GET", "/a")
        with self.assertRaises(Failure) as raised:
            second.request("GET", "/b")
        self.assertEqual(raised.exception.details["attempts"], 1)
        self.assertEqual(a.methods, ["GET"])
        self.assertEqual(b.methods, ["GET"])
        self.assertEqual(self.sleep.call_count, 2)

    def test_status_retry_and_truncation(self):
        for failure in (response(status=502), response(status=503), response(status=504),
                        response("short", length=90), ConnectionResetError()):
            with self.subTest(failure=failure):
                self.sleep.reset_mock()
                self.replies = [Wire(failure), Wire(dav(CAL), dav(""))]
                self.assertEqual(self.invoke("list" + PERIOD)["items"], [])
                self.sleep.assert_called_once()

    def test_temporary_dns_then_success(self):
        self.replies = [socket.gaierror(socket.EAI_AGAIN, "private"), Wire(dav(CAL), dav(""))]
        self.assertEqual(self.invoke("search" + PERIOD)["items"], [])
        self.sleep.assert_called_once()

    def test_oversize_never_retried(self):
        wire = Wire(response("oversized"))
        self.replies = [wire]
        with patch("agent_calendar.transport.LIMIT", 4), self.assertRaises(Failure) as raised:
            self.invoke("list" + PERIOD)
        self.assertEqual(raised.exception.details["reason"], "size_limit")
        self.assertTrue(wire.closed)
        self.sleep.assert_not_called()

    def test_no_retry_after_interrupt(self):
        self.replies = [KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.invoke("check")
        self.sleep.assert_not_called()

    def test_terminal_failures(self):
        for failure, stage, code in (
            (socket.gaierror(socket.EAI_NONAME, "private"), "dns", 4),
            (ssl.SSLCertVerificationError("private"), "tls", 4),
            (ssl.SSLError("private"), "tls", 4),
            (Wire(response(status=403)), "http", 3),
            (Wire(response(status=401)), "http", 3),
            (Wire(response(status=302)), "http", 4),
            (Wire(response(status=503, extra="Retry-After: 120\r\n")), "http", 4),
            (Wire(response("<private>")), "parse", 4),
            (Wire(response('<!DOCTYPE private><private/>')), "parse", 4),
            (Wire(dav(CAL), dav(row("<c:calendar-data>private</c:calendar-data>"))), "parse", 4),
        ):
            with self.subTest(stage=stage, code=code):
                self.replies = [failure]
                with self.assertRaises(Failure) as raised:
                    self.invoke("list" + PERIOD)
                error = raised.exception
                self.assertEqual((error.details["stage"], error.code), (stage, code))
                self.assertEqual(error.details["attempts"], 1)
                self.assertNotIn("private", str(error))
        self.sleep.assert_not_called()

    def test_calendar_without_events_is_not_empty_success(self):
        bad = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
        self.replies = [Wire(dav(CAL), dav(row(f"<c:calendar-data>{bad}</c:calendar-data>")))]
        with self.assertRaises(Problem) as raised:
            self.invoke("list" + PERIOD)
        self.assertEqual(raised.exception.code, 4)
        self.assertEqual(raised.exception.details, dict(stage="parse", reason="ical", attempts=1))
        self.sleep.assert_not_called()

    def test_broken_ical_get(self):
        self.replies = [Wire(dav(CAL), response("not a calendar", status=200))]
        with self.assertRaises(Failure) as raised:
            self.invoke("get --key demo")
        self.assertEqual(raised.exception.details["reason"], "ical")
        self.sleep.assert_not_called()

    def test_no_retry_for_writes_or_post(self):
        for method in ("PUT", "DELETE", "POST"):
            client = Client(PROFILE, budget=ReadBudget())
            wire = Wire(TimeoutError())
            self.replies = [wire]
            with self.assertRaises(Failure):
                client.request(method, "/demo/", b"test")
            self.assertEqual(wire.methods, [method])
            self.assertTrue(wire.closed)
        self.sleep.assert_not_called()

    def test_no_command_retry_for_side_effects(self):
        for command in ("meeting create --input -", "meeting propose --input -",
                        "meeting cancel --input -", "meeting update --input -",
                        "busy --email a@example.org" + PERIOD):
            with self.subTest(command=command):
                self.replies = [TimeoutError()]
                with self.assertRaises(Failure):
                    self.invoke(command)
        self.sleep.assert_not_called()

    def test_exhaustion_redacted_cli(self):
        self.replies = [TimeoutError("private")] * 3
        out, err = io.TextIOWrapper(io.BytesIO()), io.TextIOWrapper(io.BytesIO())
        self.addCleanup(out.close)
        self.addCleanup(err.close)
        self.addCleanup(logging.disable, logging.root.manager.disable)
        with (redirect_stdout(out), redirect_stderr(err), warnings.catch_warnings(),
              patch("sys.argv", ["agent-calendar", "check", "--profile", "demo"])):
            self.assertEqual(main(), 4)
        err.flush()
        out.flush()
        self.assertEqual(out.buffer.getvalue(), b"")
        raw = err.buffer.getvalue()
        details = json.loads(raw)
        self.assertEqual(details["attempts"], 3)
        self.assertEqual(details["stage"], "tcp")
        self.assertEqual(details["reason"], "timeout")
        self.assertEqual(details["kind"], "unavailable")
        for value in (b"example.org", b"private", b"demo", b"Authorization"):
            self.assertNotIn(value, raw)
        self.assertEqual(self.sleep.call_count, 2)
