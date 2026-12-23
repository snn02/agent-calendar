import unittest
from unittest.mock import patch, Mock
from tempfile import TemporaryDirectory
from pathlib import Path
from contextlib import ExitStack
from agent_calendar import profiles, Problem


class SetupTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = Path(stack.enter_context(TemporaryDirectory()))
        self.folder = directory

        def mock(path, **kw):
            return stack.enter_context(patch(path, **kw))

        mock("agent_calendar.profiles.root", return_value=directory)
        self.base = dict(
            url="https://example.org",
            timezone="UTC",
            calendar_name="Demo",
            credential_target="example",
            aliases={},
        )
        self.stdin = mock("sys.stdin.isatty", return_value=True)
        mock("sys.stderr", new=Mock())
        self.inputs = mock("agent_calendar.profiles.ask")
        self.get = mock(
            "agent_calendar.profiles.getpass.getpass", return_value="test-phrase"
        )
        self.vault = mock("agent_calendar.profiles.win32cred")
        self.vault.CredRead.return_value = dict(
            UserName="demo", CredentialBlob="test-phrase".encode("utf-16-le")
        )
        self.discovery = mock(
            "agent_calendar.dav.Client.discover",
            return_value=[
                dict(name="Me", path="/me/"),
                dict(name="Shared", path="/shared/"),
            ],
        )

    def test_setup_secret_isolated(self):
        self.inputs.side_effect = [
            "personal",
            "https://example.org",
            "UTC",
            "demo",
            "1",
            "Аня",
            "2",
            "",
        ]
        profiles.setup()
        self.vault.CredWrite.assert_called_once()
        p = profiles.profile("personal")
        self.assertEqual(p["aliases"]["аня"], "/shared/")
        self.assertNotIn("test-phrase", str(p))
        self.inputs.side_effect = ["personal"]
        with self.assertRaises(Problem):
            profiles.setup()
        self.vault.CredWrite.assert_called_once()

    def test_reuse(self):
        self.inputs.side_effect = ["new", "1", ""]
        profiles.save("example", self.base)
        profiles.setup("example")
        self.get.assert_not_called()
        self.vault.CredWrite.assert_not_called()
        self.assertEqual(profiles.profile("new")["credential_target"], "example")

    def test_rollback(self):
        self.inputs.side_effect = [
            "other",
            "https://example.org",
            "UTC",
            "demo",
            "1",
            "",
        ]
        self.vault.CredRead.return_value["UserName"] = "not-demo"
        with self.assertRaises(Problem):
            profiles.setup()
        self.vault.CredDelete.assert_called_once()
        self.assertFalse(list(self.folder.iterdir()))

    def test_no_terminal(self):
        self.stdin.return_value = False
        with self.assertRaises(Problem):
            profiles.setup()
        self.get.assert_not_called()
        self.discovery.assert_not_called()

    def test_manage_local(self):
        from agent_calendar.__main__ import run, parser

        def manage(s):
            return run(
                parser().parse_args(("profiles " + s + " --profile local").split())
            )[0]

        self.inputs.side_effect = ["local", "1", ""]
        profiles.save("example", self.base)
        profiles.setup("example", True)
        self.assertTrue(manage("show")["read_only"])
        self.assertNotIn("credential", str(manage("show")))
        self.assertTrue(manage("edit --timezone Europe/Berlin")["preview"])
        self.assertEqual(manage("show")["timezone"], "UTC")
        self.assertEqual(
            manage("edit --timezone Europe/Berlin --confirm")["timezone"],
            "Europe/Berlin",
        )
        self.stdin.return_value = False
        with self.assertRaises(Problem):
            manage("edit --access write --confirm")
        with patch("agent_calendar.__main__.Client") as client:
            with self.assertRaises(Problem):
                run(
                    parser().parse_args(
                        "add --profile local --input - --confirm".split()
                    )
                )
            client.assert_not_called()
        self.assertTrue(manage("delete")["preview"])
        self.assertEqual(manage("delete --confirm")["deleted"], "local")
        self.vault.CredDelete.assert_not_called()
        self.assertEqual(profiles.names(), ["example"])

    def test_local_only(self):
        with patch.object(profiles, "folder", side_effect=AssertionError):
            self.assertEqual(profiles.names(), [])
            with self.assertRaises(Problem):
                profiles.profile("wt-example")
            self.inputs.side_effect = ["wt-example", "https://example.org", "UTC", "demo", "1", ""]
            profiles.setup()
            self.assertEqual(profiles.names(), ["wt-example"])
            self.assertEqual(profiles.profile("wt-example")["calendar_name"], "Me")
            self.inputs.side_effect = ["WT-EXAMPLE"]
            with self.assertRaises(Problem):
                profiles.setup()

    def test_read_only_transport(self):
        from agent_calendar.dav import Client

        client = Client(dict(url="https://example.org", read_only=True), ("u", "fake"))
        with patch("http.client.HTTPSConnection") as conn:
            for method in ("PUT", "DELETE"):
                with self.assertRaises(Problem):
                    client.request(method, "/own/x.ics")
            conn.assert_not_called()

    def test_edit_lock(self):
        from agent_calendar.__main__ import run, parser

        self.inputs.side_effect = ["local", "1", ""]
        profiles.save("example", self.base)
        profiles.setup("example")

        def competing_edit(*args, **kwargs):
            with self.assertRaises(Problem) as ex:
                run(
                    parser().parse_args(
                        "profiles edit --profile local --timezone Europe/Berlin --confirm".split()
                    )
                )
            self.assertEqual(ex.exception.code, 4)
            original(*args, **kwargs)

        original = profiles.save
        with patch.object(profiles, "save", side_effect=competing_edit):
            run(
                parser().parse_args(
                    "profiles edit --profile local --access read --confirm".split()
                )
            )
        self.assertTrue(profiles.profile("local")["read_only"])
