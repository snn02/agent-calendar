"""Conditional changes to individual CalDAV resources."""

from datetime import datetime, UTC
import re
from . import Problem, require
from .events import draft, item, parse

FIELDS = {
    "summary": "SUMMARY",
    "description": "DESCRIPTION",
    "location": "LOCATION",
    "project": "X-AGENT-PROJECT",
    "category": "CATEGORIES",
    "color": "COLOR",
    "transparent": "TRANSP",
}
CONFLICT = "Версия изменилась. Снова прочитайте событие и проверьте изменения."
UNKNOWN = "Результат не подтверждён. Сверьте get --uid и list до любых повторов."


def single(cal):
    events = cal.walk("VEVENT")
    require(
        len(events) == 1
        and "METHOD" not in cal
        and all(c.name in ("VEVENT", "VTIMEZONE") for c in cal.subcomponents),
        "Изменение серии или составного ресурса не поддерживается.",
        4,
    )
    event = events[0]
    require(
        not any(
            k in event
            for k in (
                "ATTENDEE",
                "ORGANIZER",
                "RRULE",
                "RDATE",
                "RECURRENCE-ID",
                "EXDATE",
                "EXRULE",
            )
        ),
        "Приглашения и серии доступны только для чтения.",
        4,
    )
    return event


def validate(cmd, obj, confirm):
    require(
        isinstance(obj, dict) and not obj.keys() - {"uid", "etag", "changes"},
        "Передайте uid, при записи etag и изменения changes.",
    )
    uid = obj.get("uid")
    require(
        isinstance(uid, str) and uid and len(uid) <= 1024 and uid.isprintable(),
        "Проверьте UID.",
    )
    if confirm or "etag" in obj:
        require(strong(obj.get("etag")), "Нужен сильный ETag из предпросмотра.")
    changes = obj.get("changes")
    if cmd == "delete":
        require("changes" not in obj, "Для удаления достаточно uid и etag.")
    elif cmd == "move":
        require(
            isinstance(changes, dict) and set(changes) == {"start", "end"},
            "Для переноса нужны start и end.",
        )
    else:
        require(
            isinstance(changes, dict)
            and changes
            and not changes.keys() - FIELDS.keys(),
            "Проверьте поля changes.",
        )
    if changes:
        draft(
            {
                "key": "validation",
                "summary": "preview",
                "start": "2000-01-01",
                "end": "2000-01-02",
                **changes,
            },
            UTC,
        )


def strong(value):
    return isinstance(value, str) and re.fullmatch(r'"[!#-~]*"', value)


def modify(event, cmd, changes):
    if cmd == "move":
        data, _ = draft(dict(key="move", summary="move", **changes), UTC)
        times = parse(data).walk("VEVENT")[0]
        for field in ("DTSTART", "DTEND", "DURATION"):
            event.pop(field, None)
        for field in ("DTSTART", "DTEND"):
            event.add(field, times.decoded(field))
    else:
        for key, value in changes.items():
            field = FIELDS[key]
            old = event.get(field)
            require(
                not isinstance(old, list)
                and not (key == "category" and old is not None and len(old.cats) > 1),
                "Поле имеет несколько значений. Изменение отменено.",
                4,
            )
            params = dict(old.params) if old is not None else None
            event.pop(field, None)
            if key == "transparent":
                event.add(
                    field, "TRANSPARENT" if value else "OPAQUE", parameters=params
                )
            elif value:
                event.add(field, value, parameters=params)
    for field in ("DTSTAMP", "LAST-MODIFIED"):
        event.pop(field, None)
        event.add(field, datetime.now(UTC))


def snapshot(event, zone):
    return dict(
        item(event, zone),
        transparent=str(event.get("TRANSP", "")).upper() == "TRANSPARENT",
    )


def comparable(event):
    # Servers can revise bookkeeping timestamps and sequence numbers on PUT.
    from copy import deepcopy

    copy = deepcopy(event)
    for field in ("DTSTAMP", "LAST-MODIFIED", "SEQUENCE"):
        copy.pop(field, None)
    return copy.to_ical()


def change(client, path, cmd, obj, confirm, zone):
    uid = obj["uid"]
    match = client.lookup(path, uid)
    require(match, "Событие не найдено.", 4)
    url, cal, etag = match
    require(strong(etag), "Сервер не предоставил сильный ETag. Запись запрещена.", 4)
    require(obj.get("etag", etag) == etag, CONFLICT, 4)
    event = single(cal)
    before = snapshot(event, zone)
    after = None
    if cmd != "delete":
        modify(event, cmd, obj["changes"])
        after = snapshot(event, zone)
        require(after["start"] < after["end"], "Некорректный интервал.")
        if cmd == "update":
            for key in ("project", "category"):
                if key in obj["changes"]:
                    require(
                        after[key] == obj["changes"][key],
                        "Поле восстановлено из метаданных исходного календаря. Изменение не выполнено.",
                        4,
                    )
    if not confirm:
        return dict(preview=True, operation=cmd, etag=etag, before=before, after=after)
    if before == after:
        return dict(verified=True, changed=False, event=before)
    method = "DELETE" if cmd == "delete" else "PUT"
    payload = b"" if method == "DELETE" else cal.to_ical()
    try:
        status, _, _ = client.request(method, url, payload, **{"If-Match": etag})
        if status in (200, 204):
            code, data, _ = client.request("GET", url)
            if cmd == "delete" and code == 404 and client.lookup(path, uid) is None:
                return dict(verified=True, deleted=True, uid=uid)
            if cmd != "delete" and code == 200:
                observed = single(parse(data))
                if snapshot(observed, zone) == after and comparable(
                    observed
                ) == comparable(event):
                    return dict(verified=True, changed=True, event=after)
    except (Exception, KeyboardInterrupt):
        raise Problem(UNKNOWN, 5) from None
    if status == 412:
        raise Problem(CONFLICT, 4)
    raise Problem(UNKNOWN, 5)
