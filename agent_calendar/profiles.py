import ctypes
import getpass
import json
import re
import sys
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo
from win32ctypes.pywin32 import win32cred
from . import Problem, require


def folder(kind):
    buf = ctypes.create_unicode_buffer(260)
    require(
        ctypes.windll.shell32.SHGetFolderPathW(None, kind, None, 0, buf) == 0,
        "Нет доступа к профилю Windows.",
        3,
    )
    return Path(buf.value)


def root():
    return folder(28) / "agent-calendar" / "profiles"


def valid_name(name):
    return isinstance(name, str) and re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}", name
    )


def legacy():
    path = folder(40) / ".agents/config/work-time-calendar.json"
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    result = {}
    for n, p in data["connections"].items():
        if p.get("provider") == "caldav" and valid_name(n):
            result["wt-" + n] = dict(
                url=p["url"],
                calendar_name=p["calendar_name"],
                credential_target=p["credential_target"],
                timezone=data["timezone"],
                aliases={},
            )
    return result


def names():
    return sorted(
        list(legacy())
        + [p.stem[2:] for p in root().glob("p-*.json") if valid_name(p.stem[2:])]
    )


def profile(name):
    if name.startswith("wt-"):
        p = legacy().get(name)
    else:
        require(valid_name(name))
        path = root() / ("p-" + name + ".json")
        p = json.loads(path.read_text("utf-8")) if path.is_file() else None
    require(p, "Профиль не найден. Выполните profiles или setup.", 3)
    ZoneInfo(p["timezone"])
    return p


def credentials(p):
    try:
        cred = win32cred.CredRead(p["credential_target"], 1, 0)
        user = cred["UserName"]
        password = cred["CredentialBlob"].decode("utf-16-le").rstrip("\x00")
        require(user and password and p.get("user", user) == user)
        return user, password
    except Exception:
        raise Problem(
            "Проверьте запись и имя пользователя в диспетчере учётных данных Windows.",
            3,
        ) from None


def save(name, p):
    dest = root() / ("p-" + name + ".json")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix("." + uuid.uuid4().hex)
    try:
        with tmp.open("x", encoding="utf8") as f:
            json.dump(p, f, ensure_ascii=False, indent=2)
        tmp.rename(dest)  # Windows refuses to replace an existing file.
    finally:
        tmp.unlink(missing_ok=True)


def ask(label):
    print(label, end=" ", file=sys.stderr, flush=True)
    return input().strip()


def setup(source=None):
    from .dav import Client

    require(
        sys.stdin.isatty() and sys.stderr.isatty(),
        "Запустите setup в терминале Windows.",
    )
    name = ask("Имя профиля (латиница, цифры, _ или -):")
    require(
        valid_name(name)
        and not name.lower().startswith("wt-")
        and name.lower() not in [x.lower() for x in names()],
        "Имя занято или недопустимо.",
    )
    if source:
        old = profile(source)
        p = {k: old[k] for k in ("url", "timezone", "credential_target")}
        p["aliases"] = {}
        client = Client(p, credentials(old))
        p["user"] = client.user
    else:
        url = ask("Адрес CalDAV (https://…):")
        zone = ask("Часовой пояс [Europe/Moscow]:") or "Europe/Moscow"
        ZoneInfo(zone)
        user = ask("Логин:")
        p = dict(
            url=url,
            timezone=zone,
            user=user,
            credential_target="agent-calendar/" + uuid.uuid4().hex,
            aliases={},
        )
        client = Client(p, (user, getpass.getpass("Пароль приложения (скрыт): ")))
    cals = client.discover()
    for i, cal in enumerate(cals, 1):
        print(
            i,
            ascii(cal["name"]) if not cal["name"].isprintable() else cal["name"],
            file=sys.stderr,
        )

    def pick(label):
        idx = int(ask(label))
        require(1 <= idx <= len(cals))
        return cals[idx - 1]

    selected = pick("Номер собственного календаря:")
    p.update(calendar_name=selected["name"], path=selected["path"])
    while alias := ask("Короткое имя коллеги для поиска (Enter — закончить):"):
        require(alias.isprintable() and alias.casefold() not in p["aliases"])
        p["aliases"][alias.casefold()] = pick("Номер доступного календаря коллеги:")[
            "path"
        ]
    if source:
        save(name, p)
    else:
        win32cred.CredWrite(
            dict(
                Type=1,
                TargetName=p["credential_target"],
                Persist=2,
                UserName=user,
                CredentialBlob=client.password,
            )
        )
        try:
            require(
                credentials(p) == (user, client.password),
                "Не удалось проверить сохранённые данные.",
                3,
            )
            save(name, p)
        except BaseException:
            win32cred.CredDelete(p["credential_target"], 1)
            raise
    return {"profile": name, "connected": True}
