"""Offline release checks. No access to user folders or calendars."""

from pathlib import Path
import re
import runpy
from unittest import TestCase


verifier = runpy.run_path(str(Path(__file__).resolve().parents[1] / "tools" / "verify.py"))
check_names = verifier["check_names"]
manifest = sorted(verifier["PROJECT"]) + ["runtime/python.exe", "runtime/tzdata/zones"]


class Distribution(TestCase):
    def test_complete(self):
        check_names(manifest)
        for missing in ("skills/calendar-briefing/SKILL.md", "runtime/python.exe", "runtime/agent_calendar/freebusy.py",
                        "runtime/agent_calendar/transport.py",
                        "skills/agent-calendar/assets/calendar.html",
                        "skills/agent-calendar/references/propose.md"):
            with self.subTest(missing=missing), self.assertRaises(ValueError):
                check_names([name for name in manifest if name != missing])

    def test_skill_references_are_reachable_and_packaged(self):
        base = Path(__file__).resolve().parents[1]
        skill = base / "skills" / "agent-calendar"
        entry = (skill / "SKILL.md").read_text(encoding="utf-8")
        links = set(re.findall(r"\]\((references/[^)]+)\)", entry))
        references = {p.relative_to(skill).as_posix() for p in (skill / "references").glob("*.md")}
        self.assertTrue(references)
        self.assertEqual(links, references)
        self.assertEqual(
            {"skills/agent-calendar/" + path for path in links},
            {name for name in manifest if name.startswith("skills/agent-calendar/references/")},
        )

    def test_reject_user_data_and_extra_code(self):
        for extra in (
            "skills/agent-calendar/references/private.md", "skills/agent-calendar/scripts/calendar.html",
            "runtime/agent_calendar/debug.py", "runtime/settings.json",
            "runtime/profiles/p-demo.JSON", "runtime/snapshots/record.bin",
            "runtime/key.PEM", "runtime/events.ics", "runtime/../other.py",
            "runtime/icalendar/tests/unit.py", "runtime/PYTHON.EXE", "runtime/scripts/tool.exe", "notes.txt",
        ):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                check_names([*manifest, extra])
