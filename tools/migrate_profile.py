"""Run explicitly with the previous isolated Windows runtime before upgrading."""
import argparse
import hashlib
import json
import re
import sys
import uuid
from zoneinfo import ZoneInfo
from agent_calendar import profiles, require
from agent_calendar.dav import parts


def digest(name, data):
    raw = json.dumps([name, data], sort_keys=True, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def migrate(name, apply=None, undo=None):
    # Older clients validated only the source name, before adding a prefix.
    require(isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,65}", name))
    require(apply is None or undo is None)
    dest = profiles.root() / ("p-" + name + ".json")
    if undo is not None:
        import msvcrt

        # Use the same byte-range lock as profiles edit and delete.
        with dest.with_suffix(".lock").open("a+b") as lock:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            require(not dest.is_symlink() and dest.is_file())
            saved = json.loads(dest.read_text("utf8"))
            marker = saved.pop("migration")
            require(marker == undo == digest(name, saved))
            dest.rename(dest.with_suffix("." + uuid.uuid4().hex + ".retired"))
            return dict(retired=True)


    # The old runtime resolves its trusted source. No connection data from stdin.
    require(not dest.exists() and not dest.is_symlink())
    original = profiles.legacy()[name]
    fields = ("url", "timezone", "calendar_name", "credential_target")
    require(all(isinstance(original[key], str) and original[key].strip() for key in fields))
    require(type(original.get("read_only", False)) is bool)
    require(not original.keys() - set(fields) - {"aliases", "user", "path", "read_only"})
    require(original.get("aliases", {}) == {})
    data = dict(original, read_only=original.get("read_only", False))
    parts(data["url"])
    ZoneInfo(data["timezone"])
    data["user"] = profiles.credentials(data)[0]
    token = digest(name, data)
    if apply is None:
        return dict(preview=True, profile=name, calendar=data["calendar_name"],
                    timezone=data["timezone"], read_only=data["read_only"],
                    confirmation=token)
    require(apply == token)
    profiles.save(name, dict(data, migration=token))
    return dict(created=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Перенос одного профиля прежнего клиента")
    parser.add_argument("--profile", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", metavar="TOKEN", help="Применить проверенный план")
    mode.add_argument("--undo", metavar="TOKEN", help="Отключить неизменённую копию")
    opts = parser.parse_args()
    try:
        print(json.dumps(migrate(opts.profile, opts.apply, opts.undo)))
    except Exception:
        print("Profile migration failed. Check source, access, name and confirmation.",
              file=sys.stderr)
        sys.exit(4)
