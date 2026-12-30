"""Verify the Windows distribution against its staging tree and project manifest."""

from pathlib import Path
import sys
import zipfile


PROJECT = {
    "agent-calendar.cmd",
    "README.md",
    "SECURITY.md",
    "install.ps1",
    "migrate_profile.py",
    "examples/event.json",
    "skills/calendar-briefing/SKILL.md",
    "skills/agent-calendar/SKILL.md",
    "skills/agent-calendar/scripts/render.py",
    "skills/agent-calendar/assets/calendar.html",
    "skills/agent-calendar/references/availability.md",
    "skills/agent-calendar/references/display.md",
    "skills/agent-calendar/references/events.md",
    "skills/agent-calendar/references/history.md",
    "skills/agent-calendar/references/meetings.md",
    "skills/agent-calendar/references/profiles.md",
    "skills/agent-calendar/references/propose.md",
    "skills/agent-calendar/references/read.md",
}
MODULES = {
    "__init__", "__main__", "availability", "changes", "dav", "display",
    "events", "freebusy", "invitations", "meetings", "period", "profiles",
    "schedule", "series", "participation", "snapshots", "proposals", "transport",
}
PROJECT.update("runtime/agent_calendar/" + name + ".py" for name in MODULES)


def check_names(names):
    folded = {name.casefold() for name in names}
    if len(folded) != len(names) or not PROJECT.union({"runtime/python.exe"}) <= set(names):
        raise ValueError("missing or duplicate files")
    for name in names:
        if name in PROJECT:
            continue
        parts = name.casefold().split("/")
        if (
            not name.startswith("runtime/")
            or any(p in ("", ".", "..") or p.endswith((" ", ".")) for p in parts)
            or "\\" in name or ":" in name
            or parts[1] in ("agent_calendar", "bin", "scripts")
            or any(p in ("profiles", "snapshots", "backups", ".env", "test", "tests") for p in parts)
            or parts[-1].endswith((
                ".log", ".pyc", ".env", ".json", ".ics", ".key", ".pem", ".pfx",
                ".sqlite", ".db", ".cmd", ".ps1", ".bat",
            ))
        ):
            raise ValueError("unexpected runtime file")


def verify(archive, root):
    base = Path(root)
    with zipfile.ZipFile(archive) as z:
        names = z.namelist()
        check_names(names)
        expected = set()
        for file in base.rglob("*"):
            if file.is_symlink() or file.is_junction():
                raise ValueError("link in staging tree")
            if file.is_file():
                expected.add(file.relative_to(base).as_posix())
        if set(names) != expected or z.testzip():
            raise ValueError("archive contents")
        for name in names:
            if z.read(name) != (base / name).read_bytes():
                raise ValueError("archive mismatch")


if __name__ == "__main__":
    verify(*sys.argv[1:])
