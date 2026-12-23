from pathlib import Path
import sys
import zipfile

archive, root = sys.argv[1:]
base = Path(root)
with zipfile.ZipFile(archive) as z:
    names = [item.filename for item in z.infolist() if not item.is_dir()]
    expected = {f.relative_to(base).as_posix() for f in base.rglob("*") if f.is_file()}
    if len(set(names)) != len(names) or set(names) != expected or z.testzip():
        raise ValueError("archive contents")
    for name in names:
        if (
            name.endswith((".log", ".pyc", ".env"))
            or name.startswith(("runtime/bin/", "runtime/Scripts/"))
            or name
            not in {
                "agent-calendar.cmd",
                "README.md",
                "SECURITY.md",
                "install.ps1",
                "migrate_profile.py",
                "examples/event.json",
                "skills/agent-calendar/SKILL.md",
                "skills/agent-calendar/scripts/render.py",
                "skills/agent-calendar/scripts/calendar.html",
            }
            and not name.startswith("runtime/")
        ):
            raise ValueError("unexpected file")
        if z.read(name) != (base / name).read_bytes():
            raise ValueError("archive mismatch")
