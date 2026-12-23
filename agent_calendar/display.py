"""Privacy-reduced day slices for chat clients. No network or presentation code."""

from datetime import timedelta
from . import require
from .events import stamp
from .schedule import windows, conflicts


def slices(events, a, b, zone, role):
    first = a.astimezone(zone).date()
    last = b.astimezone(zone).date()
    require(
        stamp(first, zone) == a
        and stamp(last, zone) == b
        and 1 <= (last - first).days <= 100,
        "Для display задайте от 1 до 100 целых дней.",
    )
    result = {}
    entries = 0
    day = first
    while day < last:
        nxt = day + timedelta(days=1)
        x, y = stamp(day, zone), stamp(nxt, zone)
        rows = [
            e for e in events if e["start"] < y and (e["end"] > x or e["start"] >= x)
        ]
        entries += len(rows)
        require(entries <= 3000, "Сократите период.", 4)
        copies = [dict(e, uid=str(i)) for i, e in enumerate(rows)]
        overlap = {
            int(ref["uid"])
            for pair in conflicts(copies, x, y)
            for ref in pair["events"]
        }

        def clock(t):
            return "24:00" if t == y else t.astimezone(zone).strftime("%H:%M")

        def fmt(start, end):
            return clock(start) + "–" + clock(end)

        view = []
        for i, e in enumerate(rows):
            view.append(
                dict(
                    role=role,
                    time="Весь день"
                    if e["all_day"] and e["start"] <= x and e["end"] >= y
                    else fmt(max(e["start"], x), min(e["end"], y)),
                    title=e["summary"],
                    category=e["category"],
                    project=e["project"],
                    color=e["color"],
                    busy=e["busy"],
                    conflict=i in overlap,
                    answers=e.get("answers", {}),
                )
            )
        free = (
            [
                fmt(start, end)
                for start, end in windows(rows, x, y, zone, "09:00-18:00", 30, True)
            ]
            if role == "planning"
            else []
        )
        result[day.isoformat()] = dict(events=view, free=free)
        day = nxt
    return result


def collect(a, b, zone, by_role):
    result = {}
    for role, rows in by_role.items():
        days = slices(rows, a, b, zone, role)
        for day, data in days.items():
            bucket = result.setdefault(day, dict(events=[], free=[]))
            bucket["events"].extend(data["events"])
            bucket["free"].extend(data["free"])
    for bucket in result.values():
        bucket["events"].sort(key=lambda e: (e["time"] != "Весь день", e["time"]))
    return dict(days=result, roles=list(by_role), timezone=str(zone))
