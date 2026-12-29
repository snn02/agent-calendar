from contextlib import contextmanager
import json
import re
from datetime import datetime, time, timedelta, UTC, date
from icalendar import Calendar, Event
import recurring_ical_events
from . import Problem, require
from .transport import Failure


@contextmanager
def decoding_calendar(client):
    """Classify invalid server data separately from user input and network errors."""
    try:
        yield
    except Problem as exc:
        # Keep precise local safety checks, e.g. unsupported recurrence frequency.
        exc.details.update(stage="parse", reason="ical", attempts=client.transport.attempts)
        raise
    except (ValueError, TypeError, AttributeError, LookupError, OverflowError):
        raise Failure("parse", "ical", client.transport.attempts) from None


def stamp(value, zone):
    if not isinstance(value, datetime):
        value = datetime.combine(value, time.min)
    if value.tzinfo is None:
        value = value.replace(tzinfo=zone)
        require(
            value.astimezone(UTC).astimezone(zone) == value,
            "Несуществующее местное время.",
        )
    return value.astimezone(UTC)


def item(e, zone):
    start = stamp(e.start, zone)
    end = stamp(e.end, zone)
    require(end >= start and e.get("uid"), "Некорректный интервал события.", 4)
    description = str(e.get("description", ""))
    tags = e.get("categories", [])
    if not isinstance(tags, list):
        tags = [tags]
    categories = [str(x) for group in tags for x in group.cats]
    try:
        meta = json.loads(str(e.get("x-work-time-meta", "{}")))
    except ValueError:
        meta = {}

    def field(key, label):
        if isinstance(meta, dict) and isinstance(meta.get(key), str):
            return meta[key]
        match = re.search(r"^" + label + r":[ \t]*(.+)$", description, re.M)
        return match.group(1).strip() if match else ""

    return dict(
        uid=str(e["uid"]),
        start=start,
        end=end,
        all_day=not isinstance(e.start, datetime),
        summary=str(e.get("summary", "")),
        description=description,
        location=str(e.get("location", "")),
        color=str(e.get("color", "")).lower(),
        category=categories[0]
        if categories
        else field("category", "Категория").casefold(),
        project=str(e.get("x-agent-project", "")) or field("project", "Проект"),
        busy=str(e.get("transp", "")).upper() != "TRANSPARENT"
        and str(e.get("status", "")).upper() != "CANCELLED",
        status=str(e.get("status", "")).lower(),
    )


def parse(data):
    cal = Calendar.from_ical(data)
    require(
        cal.name == "VCALENDAR"
        and cal.walk("VEVENT")
        and not any(x.errors for x in cal.walk()),
        "Невозможно прочитать все события.",
        4,
    )
    for e in cal.walk("VEVENT"):
        for field in ("DTSTART", "DTEND"):
            prop = e.get(field)
            if prop is not None and prop.params.get("TZID"):
                require(
                    isinstance(prop.dt, datetime) and prop.dt.tzinfo is not None,
                    "Неизвестный часовой пояс события.",
                    4,
                )
    return cal


def expand(data, start, end, zone, participant=None, pending_for=None):
    cal = parse(data)
    rows = cal.walk("VEVENT")
    # The expansion library copies the range anchor's ID to every subsequent row.
    # Reverse its displacement to recover each occurrence's original identity.
    shifts = {}
    for e in rows:
        prop = e.get("RECURRENCE-ID")
        if prop is not None and prop.params.get("RANGE") == "THISANDFUTURE":
            key = (str(e["UID"]), prop.dt)
            require(key not in shifts, "Повторяющаяся граница серии.", 4)
            shifts[key] = e.start - prop.dt
    if any("RRULE" in e or "RDATE" in e or "RECURRENCE-ID" in e for e in rows):
        for e in rows:
            rule = e.get("RRULE", {})
            require(
                not (set(rule) & {"BYSECOND", "BYMINUTE"})
                and not set(rule.get("FREQ", [])) & {"SECONDLY", "MINUTELY"},
                "Слишком частый повтор. Выборка прервана.",
                4,
            )
        rows = recurring_ical_events.of(cal).between(
            start.astimezone(zone) - timedelta(days=1),
            end.astimezone(zone) + timedelta(days=1),
        )
    result = []
    for e in rows:
        if str(e.get("status", "")).upper() == "CANCELLED":
            continue
        if participant:
            entries = e.get("attendee", [])
            entries = entries if isinstance(entries, list) else [entries]
            if not any(
                participant.casefold() in value.casefold()
                for entry in entries
                for value in (str(entry), str(entry.params.get("CN", "")))
            ):
                continue
        row = item(e, zone)
        if "ATTENDEE" in e:
            from .meetings import participants, response
            from collections import Counter

            row["answers"] = dict(
                Counter(
                    response(person)["partstat"]
                    for person in participants(e)
                    if str(person).casefold() != str(e.get("organizer", "")).casefold()
                )
            )
        if "RECURRENCE-ID" in e:
            rid = e.decoded("RECURRENCE-ID")
            if e["RECURRENCE-ID"].params.get("RANGE") == "THISANDFUTURE":
                offset = shifts[(row["uid"], rid)]
                if isinstance(rid, datetime) and rid.tzinfo:
                    rid = e.start.astimezone(rid.tzinfo) - offset
                else:
                    rid = e.start - offset
            row["recurrence_id"] = rid.isoformat()
        if pending_for is not None:
            from .meetings import participants, response
            organizer = str(e.get("ORGANIZER", "")).lower()
            own = [a for a in participants(e) if str(a).lower() in pending_for]
            if not organizer or organizer in pending_for or not own:
                continue
            require(len(own) == 1, "Неоднозначный адрес участника.", 4)
            if response(own[0])["partstat"] != "NEEDS-ACTION":
                continue
            row = {k: row[k] for k in ("uid", "recurrence_id", "summary", "start", "end")
                   if k in row}
        if row["start"] < end and (row["end"] > start or row["start"] >= start):
            result.append(row)
    return result


COLORS = {
    "turquoise",
    "plum",
    "sandybrown",
    "limegreen",
    "lightgray",
    "gold",
    "red",
    "blue",
    "green",
    "orange",
    "purple",
    "yellow",
    "pink",
    "gray",
    "teal",
    "black",
    "navy",
    "coral",
}


def draft(obj, zone, slot=None):
    keys = {
        "key",
        "summary",
        "description",
        "category",
        "color",
        "project",
        "location",
        "start",
        "end",
        "transparent",
    }
    require(
        isinstance(obj, dict)
        and not obj.keys() - keys
        and isinstance(obj.get("transparent", False), bool),
        "Неверные поля события.",
    )
    for key, value in obj.items():
        if key == "transparent":
            continue
        require(
            isinstance(value, str)
            and len(value) <= (8000 if key == "description" else 512)
            and all(
                ch.isprintable() or (key == "description" and ch == "\n")
                for ch in value
            ),
            "Недопустимый текст события.",
        )
    require(
        re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", obj.get("key", ""))
        and obj.get("summary", "").strip(),
        "Нужны key и summary.",
    )
    require(
        obj.get("color", "") in COLORS | {""} and "," not in obj.get("category", ""),
        "Проверьте цвет и категорию.",
    )
    if slot:
        require(
            "start" not in obj and "end" not in obj and not obj.get("transparent"),
            "Для book не задавайте время или transparent.",
        )
        a, b = slot
    else:
        raw = [obj.get(key, "") for key in ("start", "end")]
        if all(re.fullmatch(r"\d{4}-\d\d-\d\d", s) for s in raw):
            a, b = map(date.fromisoformat, raw)
        else:
            times = [datetime.fromisoformat(x) for x in raw]
            require(
                all(x.tzinfo and not x.microsecond for x in times),
                "Укажите смещение UTC и целые секунды.",
            )
            a, b = [x.astimezone(UTC) for x in times]
    require(a < b, "Конец должен быть позже начала.")
    e = Event()
    e.add("uid", "ac-" + obj["key"] + "@agent-calendar")
    e.add("dtstamp", datetime.now(UTC))
    e.add("dtstart", a)
    e.add("dtend", b)
    for k in ("summary", "description", "color", "location", "category", "project"):
        if obj.get(k):
            e.add(
                {"category": "categories", "project": "x-agent-project"}.get(k, k),
                obj[k],
            )
    if obj.get("transparent"):
        e.add("transp", "TRANSPARENT")
    cal = Calendar()
    cal.add("prodid", "-//agent-calendar//EN")
    cal.add("version", "2.0")
    cal.add_component(e)
    return cal.to_ical(), item(e, zone)


def resource(path, uid):
    require(re.fullmatch(r"ac-[a-zA-Z0-9_-]{1,100}@agent-calendar", uid))
    return path + uid.split("@")[0] + ".ics"


def readback(client, url, zone):
    status, data, _ = client.request("GET", url)
    if status == 404:
        return None
    require(status == 200, "Ошибка чтения по ключу.", 4)
    with decoding_calendar(client):
        events = parse(data).walk("VEVENT")
    require(
        len(events) == 1 and "RRULE" not in events[0] and "RDATE" not in events[0],
        "Ключ занят серией.",
        4,
    )
    event = events[0]
    require(
        str(event.get("UID", ""))
        == url.rsplit("/", 1)[1].removesuffix(".ics") + "@agent-calendar",
        "UID не соответствует запрошенному ключу.",
        4,
    )
    require(
        "ATTENDEE" not in event and not event.walk("VALARM"),
        "Сервер вернул событие с участниками или напоминаниями. Проверьте календарь.",
        4,
    )
    return item(event, zone)


def create(client, path, data, expected, zone):
    url = resource(path, expected["uid"])
    current = readback(client, url, zone)
    if current:
        require(
            current == expected,
            "Ключ уже использован для другого события. Проверьте get.",
            4,
        )
        return {"created": False, "verified": True, "event": current}
    try:
        status, _, _ = client.request("PUT", url, data, **{"If-None-Match": "*"})
        observed = readback(client, url, zone)
        if observed == expected and status in (200, 201, 204, 412):
            return {"created": status != 412, "verified": True, "event": observed}
    except (Exception, KeyboardInterrupt):
        pass
    raise Problem(
        "Запись не подтверждена. Проверьте get по тому же ключу до любых повторов.", 5
    )
