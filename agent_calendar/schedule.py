from datetime import datetime, timedelta, UTC, date
from . import require
from .events import stamp


def instant(value, zone):
    if len(value) == 10:
        return stamp(date.fromisoformat(value), zone)
    d = datetime.fromisoformat(value)
    require(d.tzinfo and not d.microsecond, "Укажите дату или время со смещением UTC.")
    return d.astimezone(UTC)


def occupied(events, a, b):
    result = []
    for x, y in sorted(
        (max(a, e["start"]), min(b, e["end"])) for e in events if e["busy"]
    ):
        if x >= y:
            continue
        if result and x <= result[-1][1]:
            result[-1] = (result[-1][0], max(result[-1][1], y))
        else:
            result.append((x, y))
    return result


def local_boundary(day, clock, zone):
    local = datetime.combine(day, clock).replace(fold=0)
    value = stamp(local, zone)
    require(
        local.replace(tzinfo=zone, fold=1).astimezone(UTC) == value,
        "Неоднозначная граница при переводе часов. Используйте границы ISO со смещениями.",
    )
    return value


def windows(events, a, b, zone, hours, minutes, weekdays):
    require(1 <= minutes <= 1440, "Длительность от 1 до 1440 минут.")
    left, right = hours.split("-")
    opening, closing = [datetime.strptime(s, "%H:%M").time() for s in (left, right)]
    require(opening < closing, "Часы поиска должны быть в пределах одного дня.")
    occupied_times = occupied(events, a, b)
    day = a.astimezone(zone).date()
    while day <= (b - timedelta(microseconds=1)).astimezone(zone).date():
        if not weekdays or day.weekday() < 5:
            start = max(a, local_boundary(day, opening, zone))
            end = min(b, local_boundary(day, closing, zone))
            for x, y in occupied_times + [(end, end)]:
                if min(x, end) - start >= timedelta(minutes=minutes):
                    yield start, min(x, end)
                start = max(start, y)
                if start >= end:
                    break
        day += timedelta(days=1)


def intervals(pairs):
    return [
        {"start": s, "end": e, "minutes": (e - s).total_seconds() / 60}
        for s, e in pairs
    ]


def categories(events, a, b):
    result = []
    for e in events:
        start, end = max(a, e["start"]), min(b, e["end"])
        if start < end:
            result.append(
                dict(
                    category=e["category"] or None,
                    project=e["project"] or None,
                    start=start,
                    end=end,
                    seconds=int((end - start).total_seconds()),
                    all_day=e["all_day"],
                    busy=e["busy"],
                )
            )
    return result


def agenda(events, start, end, zone):
    lines = []
    day = start.astimezone(zone).date()
    while day < end.astimezone(zone).date():
        a, b = stamp(day, zone), stamp(day + timedelta(days=1), zone)
        rows = []
        for e in events:
            if e["start"] >= b or (e["end"] <= a and e["start"] < a):
                continue

            def clock(t):
                return t.astimezone(zone).strftime("%H:%M")

            label = (
                "весь день"
                if e["all_day"]
                else f"{clock(max(e['start'], a))}–{clock(e['end']) if e['end'] < b else '24:00'}"
            )
            details = " · ".join(filter(None, [e["category"], e["color"]]))
            text = " ".join(e["summary"].split())
            rows.append(f"  {label}  {text}" + (f"  [{details}]" if details else ""))
        lines.append(
            f"{day}  {('Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс')[day.weekday()]}"
            + ("" if rows else "  —")
        )
        lines.extend(rows)
        day += timedelta(days=1)
    return "\n".join(lines)


def conflicts(events, a, b):
    """Emit intersecting pairs with no summaries or attendee data."""

    def reference(row):
        return {k: row[k] for k in ("profile", "uid", "recurrence_id") if k in row}

    active = []
    found = []
    for row in sorted(events, key=lambda e: e["start"]):
        start, end = max(a, row["start"]), min(b, row["end"])
        if not row["busy"] or start >= end:
            continue
        active = [e for e in active if e["end"] > start]
        for other in active:
            require(
                len(found) < 10000, "Слишком много пересечений. Сократите период.", 4
            )
            found.append(
                dict(
                    start=start,
                    end=min(end, other["end"]),
                    events=[reference(other), reference(row)],
                )
            )
        active.append(row)
    return found


def excluded(values, a, b, zone):
    require(len(values) <= 32, "До 32 исключений.")

    def block(x, y):
        require(x < y, "Проверьте границы исключения.")
        return dict(start=x, end=y, busy=True)

    for value in values:
        if "/" in value:
            left, right = value.split("/")
            yield block(instant(left, zone), instant(right, zone))
        else:
            left, right = value.split("-")
            opening, closing = [
                datetime.strptime(s, "%H:%M").time() for s in (left, right)
            ]
            day = a.astimezone(zone).date()
            while day <= (b - timedelta(microseconds=1)).astimezone(zone).date():
                yield block(
                    local_boundary(day, opening, zone),
                    local_boundary(day, closing, zone),
                )
                day += timedelta(days=1)


def padded(events, before, after):
    for e in events:
        if e["busy"] and e["start"] < e["end"]:
            yield dict(start=e["start"] - before, end=e["end"] + after, busy=True)
