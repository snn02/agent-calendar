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
        mock(
            "agent_calendar.profiles.legacy",
            return_value={
                "wt-example": dict(
                    url="https://example.org",
                    timezone="UTC",
                    calendar_name="Demo",
                    credential_target="example",
                    aliases={},
                )
            },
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
        profiles.setup("wt-example")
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
