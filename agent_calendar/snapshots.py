"""Per-user, expiring DPAPI snapshots of one calendar. No background service."""

import ctypes as ct
from datetime import datetime, UTC, timedelta
from hashlib import sha256
import json
import re
import uuid
from . import Problem, require
from .profiles import root
from .schedule import conflicts, instant

LIMIT = 8 * 1024 * 1024


class Blob(ct.Structure):
    _fields_ = [("size", ct.c_uint32), ("data", ct.c_void_p)]


def protect(data, *, decrypt=False):
    """Use current-user DPAPI and CRYPTPROTECT_UI_FORBIDDEN."""
    ptr = ct.POINTER(Blob)
    api = ct.WinDLL("crypt32.dll", winmode=0x800)
    fn = api.CryptUnprotectData if decrypt else api.CryptProtectData
    fn.argtypes = [ptr, ct.c_void_p, ptr, ct.c_void_p, ct.c_void_p, ct.c_uint32, ptr]
    fn.restype = ct.c_int
    free = ct.WinDLL("kernel32.dll", winmode=0x800).LocalFree
    free.argtypes = [ct.c_void_p]
    free.restype = ct.c_void_p
    raw = ct.create_string_buffer(data)
    source = Blob(len(data), ct.addressof(raw))
    result = Blob()
    try:
        require(
            fn(ct.byref(source), None, None, None, None, 1, ct.byref(result)),
            "Ошибка защиты снимка Windows.",
            4,
        )
        return ct.string_at(result.data, result.size)
    finally:
        if result.data:
            free(result.data)


def digest(value):
    return sha256(
        json.dumps(value, default=datetime.isoformat, sort_keys=True).encode()
    ).hexdigest()


def folder():
    path = root().parent / "snapshots"
    require(
        not path.is_symlink() and not path.is_junction(),
        "Недопустимый каталог снимков.",
        4,
    )
    return path


def target(key):
    require(
        isinstance(key, str) and re.fullmatch("[0-9a-f]{32}", key),
        "Некорректный ID снимка.",
    )
    return folder() / (key + ".dpapi")


def store(obj):
    file = target(obj["id"])
    file.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(obj).encode()
    require(len(data) < LIMIT - 4096, "Сократите период.", 4)
    encrypted = protect(data)
    require(
        len(encrypted) <= LIMIT and protect(encrypted, decrypt=True) == data,
        "Проверка снимка не пройдена.",
        4,
    )
    with file.open("xb") as f:
        f.write(encrypted)


def load(key):
    file = target(key)
    require(
        file.is_file() and not file.is_symlink() and file.stat().st_size <= LIMIT,
        "Снимок недоступен.",
        4,
    )
    record = json.loads(protect(file.read_bytes(), decrypt=True))
    require(
        isinstance(record, dict)
        and record.get("id") == key
        and record.get("schema") == 1,
        "Другой формат снимка.",
        4,
    )
    return record


def prune(now):
    for file in folder().glob("*.dpapi"):
        if not re.fullmatch(r"[0-9a-f]{32}\.dpapi", file.name):
            continue
        try:
            snap = load(file.stem)
            if datetime.fromisoformat(snap["expires"]) <= now:
                file.unlink()
        except (Problem, OSError, ValueError, TypeError, KeyError):
            continue


def capture(client, path, a, b, zone):
    entries = client.read(path, a, b, zone)
    items = {}

    def ref(e):
        return json.dumps([e["uid"], e.get("recurrence_id")])

    for e in entries:
        key = ref(e)
        require(key not in items, "Повторяющийся идентификатор. Снимок неполон.", 4)
        items[key] = dict(
            start=e["start"].isoformat(),
            end=e["end"].isoformat(),
            busy=e["busy"],
            fingerprint=digest(e),
        )
    pairs = {}
    for pair in conflicts(entries, a, b):
        key = json.dumps(sorted(ref(x) for x in pair["events"]))
        pairs[key] = [pair["start"].isoformat(), pair["end"].isoformat()]
    return dict(items=items, pairs=pairs)


def compare(old, new):
    def identity(key):
        uid, instance = json.loads(key)
        return dict(uid=uid, recurrence_id=instance)

    def row(key, value):
        return dict(**identity(key), **{k: value[k] for k in ("start", "end", "busy")})

    a, b = old["items"], new["items"]

    def delta(x, y):
        return [
            dict(events=[identity(k) for k in json.loads(key)], start=v[0], end=v[1])
            for key, v in sorted(x.items())
            if y.get(key) != v
        ]

    return dict(
        appeared=[row(k, b[k]) for k in sorted(b.keys() - a.keys())],
        left_period=[row(k, a[k]) for k in sorted(a.keys() - b.keys())],
        changed=[
            dict(before=row(k, a[k]), after=row(k, b[k]))
            for k in sorted(a.keys() & b.keys())
            if a[k] != b[k]
        ],
        new_conflicts=delta(new["pairs"], old["pairs"]),
        resolved_conflicts=delta(old["pairs"], new["pairs"]),
    )


def execute(args, client, path, zone):
    now = datetime.now(UTC)
    source = digest(
        [
            args.profile,
            client.p["url"],
            client.p["calendar_name"],
            client.p["credential_target"],
            client.user,
            path,
            str(zone),
        ]
    )
    if args.cmd == "snapshot" and args.action == "create":
        require(
            not args.id and args.snapshot_start and args.snapshot_end,
            "Задайте период без ID.",
        )
        a, b = instant(args.snapshot_start, zone), instant(args.snapshot_end, zone)
        ttl = 7 if args.ttl_days is None else args.ttl_days
        require(
            a < b <= a + timedelta(days=367) and 1 <= ttl <= 30,
            "Период до 367 дней, хранение от 1 до 30 дней.",
        )
        details = dict(
            start=a.isoformat(),
            end=b.isoformat(),
            expires=(now + timedelta(days=ttl)).isoformat(),
            created=now.isoformat(),
        )
        if not args.confirm:
            return dict(preview=True, profile=args.profile, **details)
        key = uuid.uuid4().hex
        record = dict(
            id=key,
            schema=1,
            source=source,
            **details,
            **capture(client, path, a, b, zone),
        )
        store(record)
        require(load(key) == record, "Проверьте список снимков.", 4)
        return dict(id=key, verified=True, **details)
    if args.cmd == "snapshot":
        require(
            args.snapshot_start is None
            and args.snapshot_end is None
            and args.ttl_days is None,
            "Период задаётся при создании.",
        )
        if args.action == "list":
            require(args.id is None and not args.confirm)
            results = []
            complete = True
            for file in sorted(folder().glob("*.dpapi")):
                if not re.fullmatch(r"[0-9a-f]{32}\.dpapi", file.name):
                    continue
                try:
                    r = load(file.stem)
                    valid = (
                        r["source"] == source
                        and datetime.fromisoformat(r["expires"]) > now
                    )
                except (Problem, OSError, ValueError, TypeError, KeyError):
                    complete = False
                    continue
                if valid:
                    results.append(
                        {k: r[k] for k in ("id", "start", "end", "created", "expires")}
                    )
            return dict(snapshots=results, complete=complete)
    record = load(args.id)
    require(
        record["source"] == source and datetime.fromisoformat(record["expires"]) > now,
        "Снимок истёк или принадлежит другому календарю.",
        3,
    )
    if args.cmd == "snapshot":
        if not args.confirm:
            return dict(preview=True, delete=args.id)
        target(args.id).unlink()
        return dict(deleted=args.id, verified=not target(args.id).exists())
    a, b = [datetime.fromisoformat(record[k]) for k in ("start", "end")]
    return dict(
        id=args.id, start=a, end=b, **compare(record, capture(client, path, a, b, zone))
    )
