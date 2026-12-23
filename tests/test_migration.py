import json
import runpy
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent_calendar import profiles, Problem

migrate = runpy.run_path(str(Path(__file__).resolve().parents[1] / "tools" / "migrate_profile.py"))["migrate"]


class Migration(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(profiles, "root", return_value=folder / "profiles"))
        self.name = "wt-test"
        self.src = dict(calendar_name="Demo", url="https://example.org", timezone="UTC",
                        credential_target="vault-demo", aliases={}, read_only=True)
        self.enterContext(patch.object(profiles, "legacy", create=True,
                                       return_value={self.name: self.src}))
        self.auth = self.enterContext(patch.object(profiles, "credentials",
                                                   return_value=("demo", "never-copy")))
        settings = {"actuals": {"profile": self.name, "calendar": "Demo"}}
        (folder / "settings.json").write_text(json.dumps(settings), "utf8")

    def test_prepare_apply_rollback(self):
        plan = migrate(self.name)
        self.assertNotIn("vault-demo", str(plan))
        self.assertEqual(profiles.names(), [])
        token = plan["confirmation"]
        migrate(self.name, apply=token)
        name, local = profiles.configured("actuals")
        self.assertEqual(self.name, name)
        self.assertEqual(local["credential_target"], "vault-demo")
        self.assertTrue(local["read_only"])
        self.assertNotIn("never-copy", str(local))
        with self.assertRaises(Problem):
            migrate(name, apply=token)
        with self.assertRaises(Problem):
            migrate(name, undo="wrong")
        migrate(name, undo=token)
        self.assertEqual(profiles.names(), [])

    def test_preserve_edits(self):
        token = migrate(self.name)["confirmation"]
        migrate(self.name, apply=token)
        profiles.save(self.name, dict(profiles.profile(self.name), timezone="Europe/Berlin"),
                      replace=True)
        with self.assertRaises(Problem):
            migrate(self.name, undo=token)
        self.assertEqual(profiles.profile(self.name)["timezone"], "Europe/Berlin")

    def test_changed_plan_or_denied(self):
        token = migrate(self.name)["confirmation"]
        self.src["read_only"] = False
        with self.assertRaises(Problem):
            migrate(self.name, apply=token)
        self.auth.side_effect = Problem("No access", 3)
        with self.assertRaises(Problem):
            migrate(self.name)
        self.assertEqual(profiles.names(), [])

    def test_invalid_or_extra_fields(self):
        with self.assertRaises(Problem):
            migrate("../demo")
        self.src["password"] = "never-copy"
        with self.assertRaises(Problem):
            migrate(self.name)
        self.assertEqual(profiles.names(), [])
