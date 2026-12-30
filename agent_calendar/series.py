"""Organizer edits of a single CalDAV resource. Never split off a second UID."""
from copy import deepcopy
from datetime import datetime, timedelta, UTC
from zoneinfo import ZoneInfo
from icalendar import Calendar

from . import require
from .changes import snapshot
from .events import expand
from .invitations import recipients, properties_for_check
from .meetings import revision
from .proposals import active, check_dates, moment, utc
from .schedule import local_boundary


INVALID = "Неоднозначная или неподдерживаемая серия. Запись запрещена."
DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
RULES = ("RRULE", "EXDATE", "RDATE")


def replace(event, name, value, **params):
    event.pop(name, None)
    if value is not None:
        event.add(name, value, parameters=params or None)


def dates(event, field):
    groups = event.get(field, [])
    return [utc(v.dt) for group in (groups if isinstance(groups, list) else [groups])
            for v in group.dts]


def metadata(cal, master):
    def listed(field):
        groups = master.get(field, [])
        return [v.dt for group in (groups if isinstance(groups, list) else [groups])
                for v in group.dts if not isinstance(v.dt, tuple)]

    return dict(
        timezone=str(getattr(master.start, "tzinfo", None) or "floating"),
        rule=master["RRULE"].to_ical().decode("ascii") if "RRULE" in master else None,
        excluded=listed("EXDATE"), additional=listed("RDATE"),
        exceptions=[
            dict(recurrence_id=e.decoded("RECURRENCE-ID"),
                 scope=str(e["RECURRENCE-ID"].params.get("RANGE", "instance")),
                 start=e.start, end=e.end, sequence=revision(e),
                 status=str(e.get("STATUS", "CONFIRMED")))
            for e in cal.walk("VEVENT") if "RECURRENCE-ID" in e
        ],
    )


def create(event, config, zone):
    require(isinstance(config, dict) and not config.keys() - {
        "frequency", "interval", "count", "until", "byday", "timezone", "exdate", "rdate"
    }, "Проверьте поля recurrence.")
    if "timezone" in config:
        require(isinstance(config["timezone"], str))
        zone = ZoneInfo(config["timezone"])
    check_dates(event)
    start, end = event.start.astimezone(zone), event.end.astimezone(zone)
    for name, value in (("DTSTART", start), ("DTEND", end)):
        require(local_boundary(value.date(), value.time(), zone) == utc(value), INVALID)
        replace(event, name, value)
    freq = config.get("frequency")
    interval = config.get("interval", 1)
    require(freq in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")
            and type(interval) is int and 1 <= interval <= 366)
    rule = dict(FREQ=freq, INTERVAL=interval)
    require(not ("count" in config and "until" in config), "Выберите count или until.")
    if "count" in config:
        n = config["count"]
        require(type(n) is int and 2 <= n <= 1000)
        rule["COUNT"] = n
    if "until" in config:
        until = moment(config["until"])
        require(until > utc(start))
        rule["UNTIL"] = until
    if "byday" in config:
        days = config["byday"]
        require(freq == "WEEKLY" and isinstance(days, list)
                and all(d in DAYS for d in days) and len(set(days)) == len(days)
                and DAYS[start.weekday()] in days, "Проверьте дни недели и начало серии.")
        rule["BYDAY"] = days
    event.add("rrule", rule)
    used = set()
    for key in ("exdate", "rdate"):
        values = config.get(key, [])
        require(isinstance(values, list) and len(values) <= 100)
        for raw in values:
            dt = moment(raw)
            require(dt >= utc(start) and dt not in used, "Проверьте даты исключений.")
            local = dt.astimezone(zone)
            require(local_boundary(local.date(), local.time(), zone) == dt, INVALID)
            original = Calendar()
            original.add_component(event)
            occurs = any(row["start"] == dt for row in expand(
                original.to_ical(), dt, dt + timedelta(seconds=1), zone))
            require(occurs == (key == "exdate"),
                    "EXDATE должен указывать на повтор, RDATE — на новую дату.")
            used.add(dt)
            event.add(key, dt.astimezone(zone))


def inspect(cal, uid, known):
    events = cal.walk("VEVENT")
    masters = [e for e in events if "RECURRENCE-ID" not in e]
    require(len(masters) == 1 and "METHOD" not in cal
            and all(c.name in ("VEVENT", "VTIMEZONE") for c in cal.subcomponents),
            INVALID, 4)
    master = masters[0]
    require(("RRULE" in master or "RDATE" in master)
            and not isinstance(master.get("RRULE"), list), INVALID, 4)
    allowed = recipients(master, known)
    overrides = {}
    for e in events:
        check_dates(e)
        require(e.get("UID") == uid and active(e) and "DTEND" in e
                and utc(e.start) < utc(e.end) and not e.subcomponents
                and "ATTACH" not in e and "EXRULE" not in e
                and str(e.get("ORGANIZER")) == str(master["ORGANIZER"])
                and recipients(e, known) == allowed, INVALID, 4)
        if e is not master:
            rid = utc(e.decoded("RECURRENCE-ID"))
            require(rid not in overrides and not set(RULES).intersection(e)
                    and e["RECURRENCE-ID"].params.get("RANGE") in (None, "THISANDFUTURE"),
                    INVALID, 4)
            overrides[rid] = e
    return master, overrides


def fingerprint(cal):
    return sorted((properties_for_check(e), revision(e)) for e in cal.walk("VEVENT"))


def bump(event, seq):
    require(seq < 2147483647, INVALID, 4)
    replace(event, "SEQUENCE", seq + 1)
    replace(event, "DTSTAMP", datetime.now(UTC))


def move_all(master, overrides, start, end, seq):
    zone = master.start.tzinfo
    offset = start.replace(tzinfo=None) - master.start.replace(tzinfo=None)

    def shift(value):
        wall = value.astimezone(zone).replace(tzinfo=None) + offset
        return local_boundary(wall.date(), wall.time(), zone).astimezone(zone)

    rule = master.get("RRULE", {})
    require(not set(rule) - {"FREQ", "INTERVAL", "BYDAY", "COUNT", "UNTIL", "WKST"},
            "Сложное правило нельзя безопасно сдвинуть.", 4)
    days = (start.date() - master.start.date()).days
    if days and rule:
        require(rule.get("FREQ") in (["DAILY"], ["WEEKLY"]),
                "Для месячных и годовых серий можно изменить только время в тот же день.", 4)
    if days and "BYDAY" in rule:
        require(rule["FREQ"] == ["WEEKLY"] and all(d in DAYS for d in rule["BYDAY"])
                and (days % 7 == 0 or len(rule["BYDAY"]) == 1), INVALID, 4)
        rule["BYDAY"] = [DAYS[(DAYS.index(d) + days) % 7] for d in rule["BYDAY"]]
    if "UNTIL" in rule:
        rule["UNTIL"] = [utc(shift(utc(rule["UNTIL"][0])))]
    for name in ("RDATE", "EXDATE"):
        values = dates(master, name)
        if values:
            replace(master, name, [shift(dt) for dt in values])
    for key, event in overrides.items():
        generated = event.get(FUTURE) == slot_key(event)
        params = event["RECURRENCE-ID"].params
        replace(event, "RECURRENCE-ID", shift(key),
                **({"RANGE": params["RANGE"]} if "RANGE" in params else {}))
        replace(event, "DTSTART", shift(event.start))
        replace(event, "DTEND", shift(event.end))
        if generated:
            replace(event, FUTURE, slot_key(event))
        bump(event, seq)
    replace(master, "DTSTART", start)
    replace(master, "DTEND", end)
    bump(master, seq)


def occurrence(cal, master, overrides, rid):
    # Resolve by original identity, even when a previous override moved the meeting.
    base = deepcopy(cal)
    base.subcomponents = [c for c in base.subcomponents if "RECURRENCE-ID" not in c]
    zone = master.start.tzinfo
    local = rid.astimezone(zone)
    require(local_boundary(local.date(), local.time(), zone) == rid, INVALID, 4)
    hits = [e for e in expand(base.to_ical(), rid, rid + timedelta(seconds=1), zone)
            if e["start"] == rid]
    require(len(hits) == 1, "Повтор не найден или исключён.", 4)
    if rid in overrides:
        return overrides[rid]
    prior = [k for k, e in overrides.items()
             if k < rid and "RANGE" in e["RECURRENCE-ID"].params]
    anchor = max(prior) if prior else utc(master.start)
    source = overrides[anchor] if prior else master
    event = deepcopy(source)
    for name in RULES:
        event.pop(name, None)
    date = rid.astimezone(zone)
    start = date + (source.start.astimezone(zone) - anchor.astimezone(zone))
    end = start + (source.end.astimezone(zone) - source.start.astimezone(zone))
    replace(event, "DTSTART", start)
    replace(event, "DTEND", end)
    replace(event, "RECURRENCE-ID", date)
    return event


def truncate(cal, master, rid):
    require(rid > utc(master.start), "Для отмены с первого повтора выберите series.", 4)
    rule = master.get("RRULE")
    if rule:
        if "COUNT" in rule:
            # An RDATE can be later than the final COUNT occurrence. Replacing
            # COUNT with UNTIL in that case would silently extend the series.
            from dateutil.rrule import rrulestr
            require(1 <= rule["COUNT"][0] <= 10000 and "UNTIL" not in rule
                    and rule.get("FREQ") in (["DAILY"], ["WEEKLY"], ["MONTHLY"], ["YEARLY"]),
                    INVALID, 4)
            count = 0
            for dt in rrulestr(rule.to_ical().decode("ascii"), dtstart=master.start):
                if utc(dt) >= rid:
                    break
                count += 1
            require(count, INVALID, 4)
            rule["COUNT"] = [count]
        else:
            old = rule.get("UNTIL", [rid])[0]
            rule["UNTIL"] = [min(utc(old), rid - timedelta(seconds=1))]
    for field in ("RDATE", "EXDATE"):
        keep = [d.astimezone(master.start.tzinfo) for d in dates(master, field) if d < rid]
        replace(master, field, keep or None)
    cal.subcomponents = [c for c in cal.subcomponents if "RECURRENCE-ID" not in c
                         or utc(c.decoded("RECURRENCE-ID")) < rid]


FUTURE = "X-AGENT-CALENDAR-FUTURE"
MAX_RESOURCE = 1024 * 1024
LIMIT = "Слишком большая серия для безопасного переноса. Запись не выполнялась."


def original_dates(master):
    """Enumerate the complete base set, without applying detached overrides."""
    from dateutil.rrule import rrulestr

    zone = master.start.tzinfo
    rule = master.get("RRULE")
    ids = {utc(master.start)}
    if rule:
        require(("COUNT" in rule) != ("UNTIL" in rule),
                "Для переноса future нужна конечная серия с COUNT или UNTIL.", 4)
        require(not set(rule) - {"FREQ", "INTERVAL", "COUNT", "UNTIL", "BYDAY", "WKST"}
                and rule.get("FREQ") in (["DAILY"], ["WEEKLY"], ["MONTHLY"], ["YEARLY"])
                and ("BYDAY" not in rule or (rule["FREQ"] == ["WEEKLY"]
                     and all(d in DAYS for d in rule["BYDAY"])))
                and 1 <= rule.get("INTERVAL", [1])[0] <= 366, INVALID, 4)
        if "COUNT" in rule:
            require(1 <= rule["COUNT"][0] <= 1000, LIMIT, 4)
        recurrence = rrulestr(rule.to_ical().decode("ascii"), dtstart=master.start)
        total = 0
        for index, value in enumerate(recurrence):
            require(index < 1000, LIMIT, 4)
            require(index or utc(value) == utc(master.start), INVALID, 4)
            require(local_boundary(value.date(), value.time(), zone) == utc(value), INVALID, 4)
            ids.add(utc(value))
            total += 1
        require(total and ("COUNT" not in rule or total == rule["COUNT"][0]), INVALID, 4)
    ids.update(dates(master, "RDATE"))
    require(len(ids) <= 1000, LIMIT, 4)
    return ids.difference(dates(master, "EXDATE"))


def slot_key(event):
    # A time edit from another client detaches a generated override.
    return "/".join(utc(v).strftime("%Y%m%dT%H%M%SZ") for v in (event.start, event.end))


def move_future(cal, master, overrides, target, rid, start, end, seq):
    """Encode a bounded move in a single PUT for exact-ID scheduling services."""
    require(not any("RANGE" in e["RECURRENCE-ID"].params for e in overrides.values()),
            "В серии уже есть RANGE. Нельзя безопасно заменить границу автоматически.", 4)
    ids = original_dates(master)
    require(rid in ids and set(overrides) <= ids, INVALID, 4)
    zone = master.start.tzinfo
    shift = start.replace(tzinfo=None) - rid.astimezone(zone).replace(tzinfo=None)
    duration = end.replace(tzinfo=None) - start.replace(tzinfo=None)
    require(duration > timedelta(0) and duration == utc(end) - utc(start), INVALID, 4)
    size = len(cal.to_ical())
    require(size <= MAX_RESOURCE, LIMIT, 4)
    moved, kept = [], []
    starts = set()
    for key in sorted(ids):
        existing = overrides.get(key)
        generated = existing is not None and existing.get(FUTURE) == slot_key(existing)
        if key < rid or (key > rid and existing is not None and not generated):
            when = utc(existing.start) if existing is not None else key
            if key > rid:
                kept.append(key)
        else:
            require(len(moved) < 100, LIMIT, 4)
            original = key.astimezone(zone)
            require(local_boundary(original.date(), original.time(), zone) == key, INVALID, 4)
            wall = original.replace(tzinfo=None) + shift
            until = wall + duration
            when = local_boundary(wall.date(), wall.time(), zone)
            finish = local_boundary(until.date(), until.time(), zone)
            require(finish - when == duration, "Переход часов меняет длительность встречи.", 4)
            if existing is not None:
                size -= len(existing.to_ical())
            if key == rid:
                event = target
            elif existing is not None:
                event = existing
            else:
                event = deepcopy(master)
                for field in RULES:
                    event.pop(field, None)
            replace(event, "RECURRENCE-ID", original)
            replace(event, "DTSTART", when.astimezone(zone))
            replace(event, "DTEND", finish.astimezone(zone))
            replace(event, FUTURE, slot_key(event))
            bump(event, seq)
            size += len(event.to_ical())
            require(size <= MAX_RESOURCE, LIMIT, 4)
            if existing is None:
                cal.add_component(event)
            moved.append(key)
        require(when not in starts, "Два повтора получили бы одно начало.", 4)
        starts.add(when)
    require(len(cal.to_ical()) <= MAX_RESOURCE, LIMIT, 4)
    return dict(strategy="explicit_instances", affected=moved, preserved=kept)


def edit(cal, obj, op, zone, known):
    master, overrides = inspect(cal, obj["uid"], known)
    scope = obj.get("scope")
    require(scope in ("series", "instance", "future")
            and (scope != "series") == ("recurrence_id" in obj),
            "Нужны scope и для instance или future исходный recurrence_id.")
    rid = moment(obj["recurrence_id"]) if scope != "series" else None
    target = occurrence(cal, master, overrides, rid) if rid else master
    tz = master.start.tzinfo
    old = snapshot(target, zone)
    info = dict(scope=scope, recurrence_id=rid, original=metadata(cal, master))
    seq = max(revision(e) for e in cal.walk("VEVENT"))
    if scope == "instance":
        require("RANGE" not in target["RECURRENCE-ID"].params,
                "Граница изменения всей последующей серии. Выберите другую дату.", 4)
    if op == "cancel":
        if scope == "series":
            return master, old, info
        if scope == "future":
            truncate(cal, master, rid)
        else:
            if rid in overrides:
                cal.subcomponents = [c for c in cal.subcomponents if c is not target]
            master.add("EXDATE", rid.astimezone(tz))
        bump(master, seq)
        target = master
    else:
        changes = obj.get("changes")
        require(isinstance(changes, dict) and changes.keys() == {"start", "end"},
                "Для переноса серии нужны start и end.")
        start, end = (moment(changes[k]).astimezone(tz) for k in ("start", "end"))
        require(utc(start) < utc(end) and (utc(start), utc(end)) != (old["start"], old["end"]))
        for dt in (start, end):
            require(local_boundary(dt.date(), dt.time(), tz) == utc(dt), INVALID)
        if scope == "series":
            move_all(master, overrides, start, end, seq)
        elif scope == "future":
            info.update(move_future(cal, master, overrides, target, rid, start, end, seq))
        else:
            target.pop(FUTURE, None)
            replace(target, "DTSTART", start)
            replace(target, "DTEND", end)
            bump(target, seq)
            if rid not in overrides:
                cal.add_component(target)
    info["result"] = metadata(cal, master)
    return target, old, info
