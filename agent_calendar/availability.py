"""Visible calendar entries are not a corporate directory."""

from http.client import HTTPException
from xml.etree.ElementTree import ParseError
from datetime import timedelta, time
from bisect import bisect_right
from . import Problem, require
from .dav import D, resolve
from .meetings import properties, link, addresses, valid_mail
from .schedule import occupied, padded, windows


def people(client, cals, owner, aliases, action, text):
    require(text.strip() and text.isprintable(), "Укажите имя.")
    choices = [c for c in cals if c["path"] != owner]
    if action == "search":
        key = text.casefold()
        items = []
        for c in choices:
            short = [a for a, path in aliases.items() if path == c["path"]]
            if key in c["name"].casefold() or any(key in a for a in short):
                items.append(dict(name=c["name"], aliases=short))
        return dict(items=items)
    key = text.strip().casefold()
    matches = [
        c
        for c in choices
        if c["name"].casefold() == key or c["path"] == aliases.get(key)
    ]
    require(len(matches) == 1, "Нужно полное имя или однозначный псевдоним.", 3)
    path = matches[0]["path"]
    found = next((c for c in choices if c["path"] == path), None)
    require(found, "Календарь недоступен.", 3)
    info = properties(client, path, "<d:owner/>")
    who = link(client, info, D + "owner")
    my = link(client, properties(client, owner, "<d:owner/>"), D + "owner")
    emails = []
    if who and my and who.rstrip("/") != my.rstrip("/"):
        pr = properties(client, who, "<c:calendar-user-address-set/>")
        emails = sorted(s[7:] for s in addresses(pr) if valid_mail(s))
    return dict(name=found["name"], owner_emails=emails, unique=len(emails) == 1)


def matrix(client, cals, path, aliases, args, a, b, zone, before, after, blocks):
    if args.repeat:
        if args.interval is None:
            args.interval = 1
        require(1 <= args.interval <= 12, "Интервал от 1 до 12 недель.")
        require(args.step is None or 5 <= args.step <= 1440, "Шаг поиска от 5 до 1440 минут.")
        require(all(dt.astimezone(zone).time() == time.min for dt in (a, b)),
                "Для повторов укажите период в полных местных днях.")
    else:
        require(args.interval is None and args.step is None, "Укажите --repeat weekly.")
        require(b - a <= timedelta(days=31, hours=1), "Сократите период до 31 дня.", 2)
    require(args.people or args.emails, "Укажите коллегу через --with или --with-email.")
    columns = [dict(owner=True)]
    paths = [path]
    for name in args.people:
        selected = resolve(cals, name, aliases)
        require(selected not in paths, "Повтор или собственный календарь.", 3)
        paths.append(selected)
        columns.append(
            dict(name=next(c["name"] for c in cals if c["path"] == selected))
        )
    from .freebusy import collect

    def flag(rows):
        if rows is None:
            return None
        spans = occupied(padded(rows, before, after), a, b)
        return [end for _, end in spans], spans

    flags = []
    for target in paths:
        try:
            rows = client.read(target, a - after, b + before, zone)
            flags.append(flag(rows))
        except (Problem, OSError, ValueError, KeyError, HTTPException, ParseError):
            if target == path:
                raise
            flags.append(None)

    responses = collect(client, args.emails, a - after, b + before, partial=True)
    for index, rows in enumerate(responses, 1):
        columns.append(dict(email_index=index))
        flags.append(flag(rows))

    def state(pair, x, y):
        if pair is None:
            return "unknown"
        ends, spans = pair
        idx = bisect_right(ends, x)
        return "busy" if idx < len(spans) and spans[idx][0] < y else "free"

    if args.repeat:
        result = weekly(args, a, b, zone, flags, blocks, state)
        return dict(timezone=str(zone), columns=columns, slots=result,
                    repeat=args.repeat, interval=args.interval,
                    complete=None not in flags and not any(s["unknown_count"] for s in result))

    slots = []
    delta = timedelta(minutes=args.minutes)
    for x, end in windows(blocks, a, b, zone, args.hours, args.minutes, args.weekdays):
        while x + delta <= end:
            require(len(slots) < 5000, "Сократите период или увеличьте интервал.", 4)
            states = [state(pair, x, x + delta) for pair in flags]
            slots.append(
                dict(
                    start=x,
                    end=x + delta,
                    states=states,
                    all_free=all(s == "free" for s in states),
                )
            )
            x += delta
    return dict(
        timezone=str(zone), columns=columns, slots=slots, complete=None not in flags
    )


def weekly(args, a, b, zone, flags, blocks, state):
    """Enumerate local times, keeping missing and ambiguous DST slots visible."""
    from datetime import datetime
    from .schedule import local_boundary

    first, stop = a.astimezone(zone), b.astimezone(zone)
    step = args.step if args.step is not None else args.minutes
    opening, closing = [datetime.strptime(s, "%H:%M") for s in args.hours.split("-")]
    delta = timedelta(minutes=args.minutes)
    excluded = occupied(blocks, a, b)
    mask = ([end for _, end in excluded], excluded)
    slots = []
    for offset in range(7 * args.interval):
        day = first.date() + timedelta(days=offset)
        if day >= stop.date() or (args.weekdays and day.weekday() >= 5):
            continue
        clock = opening
        while clock + delta <= closing:
            require(len(slots) < 5000, "Увеличьте шаг поиска.", 4)
            busy, unknown = [], []
            count = 0
            date = day
            while date < stop.date():
                count += 1
                try:
                    x = local_boundary(date, clock.time(), zone)
                    y = local_boundary(date, (clock + delta).time(), zone)
                except Problem:
                    unknown.append(date.isoformat())
                else:
                    if y - x != delta:
                        unknown.append(date.isoformat())
                    elif state(mask, x, y) == "busy" or any(
                        state(pair, x, y) == "busy" for pair in flags
                    ):
                        busy.append(date.isoformat())
                    elif None in flags:
                        unknown.append(date.isoformat())
                date += timedelta(weeks=args.interval)
            if count > 1:
                slots.append(dict(
                    first_date=day.isoformat(), weekday=day.isoweekday(),
                    time=clock.strftime("%H:%M"), minutes=args.minutes,
                    total=count, free_count=count - len(busy) - len(unknown),
                    busy_count=len(busy), unknown_count=len(unknown),
                    busy_dates=busy, unknown_dates=unknown,
                    all_free=not busy and not unknown,
                ))
            clock += timedelta(minutes=step)
    return slots


def ignore_one(client, path, uid, rows):
    require(
        uid.strip() and uid.isprintable() and len(uid) <= 1024, "Нужен UID события."
    )
    match = client.lookup(path, uid)
    require(match, "Событие для переноса не найдено.", 4)
    events = match[1].walk("VEVENT")
    require(
        len(events) == 1
        and not any(
            k in events[0]
            for k in ("RRULE", "RDATE", "RECURRENCE-ID", "EXDATE", "EXRULE")
        ),
        "Серии исключать нельзя.",
        4,
    )
    require(
        sum(e["uid"] == uid for e in rows) <= 1
        and not any(e["uid"] == uid and "recurrence_id" in e for e in rows),
        "Неоднозначный UID.",
        4,
    )
    return [e for e in rows if e["uid"] != uid]
