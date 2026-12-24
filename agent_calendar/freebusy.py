"""CalDAV scheduling queries for one explicitly identified recipient at a time."""

import re
from datetime import UTC, timedelta, datetime
from uuid import uuid4

from defusedxml.ElementTree import fromstring
from icalendar import Calendar, FreeBusy

from . import Problem, require
from .dav import C, D
from .meetings import (
    RIGHTS, addresses, link, principal, privileges, properties, valid_mail,
)
from .profiles import allow_write


UNKNOWN = "Занятость по адресу неизвестна. Проверьте доступ и поддержку VFREEBUSY."


def validate_addresses(emails):
    require(
        len(emails) <= 20
        and all(valid_mail("mailto:" + value) for value in emails)
        and len({value.lower() for value in emails}) == len(emails),
        "Укажите разные корректные адреса без mailto:.",
    )


def validate(emails, start, end):
    validate_addresses(emails)
    require(
        start < end <= start + timedelta(days=31, hours=1)
        and not (start.microsecond or end.microsecond),
        "Для VFREEBUSY укажите до 31 дня с точностью до секунды.",
    )


def outbox(client):
    # This schedules an outbound query, so retain the normal POST policy.
    allow_write(client.p)
    who, pr = principal(client)
    senders = [v for v in addresses(pr) if valid_mail(v)]
    box = link(client, pr, C + "schedule-outbox-URL")
    require(box and len(senders) == 1, UNKNOWN, 4)
    info = properties(client, box, RIGHTS)
    owner = link(client, info, D + "owner")
    kind = info.get(D + "resourcetype")
    require(
        owner and owner.rstrip("/") == who.rstrip("/")
        and kind is not None and kind.find(C + "schedule-outbox") is not None
        and privileges(info) & {D + "all", C + "schedule-send", C + "schedule-send-freebusy"},
        UNKNOWN, 4,
    )
    return box, senders[0]


def single(node, tag):
    items = node.findall(tag)
    require(len(items) == 1, UNKNOWN, 4)
    return items[0]


def value(node, tag):
    child = single(node, tag)
    require(not len(child) and child.text, UNKNOWN, 4)
    return child.text


def reply(data, uid, sender, target, start, end):
    root = fromstring(data, forbid_dtd=True)
    require(
        root.tag == C + "schedule-response"
        and root.find(".//" + D + "error") is None
        and root.find(".//" + C + "error") is None,
        UNKNOWN, 4,
    )
    row = single(root, C + "response")
    recipient = value(single(row, C + "recipient"), D + "href")
    require(
        recipient.isascii() and recipient.lower() == target.lower()
        and value(row, C + "request-status").partition(";")[0] == "2.0",
        UNKNOWN, 4,
    )
    data = value(row, C + "calendar-data")
    # The parser silently keeps only the last value of repeated parameters.
    for line in re.sub(r"\r?\n[ \t]", "", data).splitlines():
        key = line.strip().upper()
        if key.startswith(("FREEBUSY", "ATTENDEE", "ORGANIZER")):
            for param in ("FBTYPE", "SCHEDULE-STATUS"):
                require(len(re.findall(r";\s*" + param + r"\s*=", key)) <= 1, UNKNOWN, 4)
    cal = Calendar.from_ical(data)
    require(
        cal.name == "VCALENDAR" and not cal.errors and cal.get("METHOD") == "REPLY"
        and cal.get("VERSION") == "2.0"
        and isinstance(cal.get("PRODID"), str) and cal["PRODID"].strip()
        and len(cal.subcomponents) == 1,
        UNKNOWN, 4,
    )
    item = cal.subcomponents[0]
    require(
        item.name == "VFREEBUSY" and not item.errors and not item.subcomponents
        and not any(k in item for k in ("RRULE", "RDATE", "EXDATE", "RECURRENCE-ID"))
        and item.get("UID") == uid
        and item.decoded("DTSTAMP").utcoffset() == timedelta()
        and item.decoded("DTSTART") == start and item.decoded("DTEND") == end
        and str(item.get("REQUEST-STATUS", "2.0")).partition(";")[0] == "2.0",
        UNKNOWN, 4,
    )
    for field, expected in (("ORGANIZER", sender), ("ATTENDEE", target)):
        actual = item[field]
        require(
            isinstance(actual, str) and actual.isascii()
            and actual.lower() == expected.lower()
            and actual.params.get("SCHEDULE-STATUS", "2.0") == "2.0",
            UNKNOWN, 4,
        )
    periods = item.get("FREEBUSY", [])
    result = []
    for period in periods if isinstance(periods, list) else [periods]:
        a, b = period.start, period.end
        require(
            a.utcoffset() == b.utcoffset() == timedelta() and a < b,
            UNKNOWN, 4,
        )
        if str(period.params.get("FBTYPE", "BUSY")).upper() != "FREE":
            result.append(dict(start=max(start, a), end=min(end, b), busy=True))
    return result


def query(client, box, sender, target, start, end):
    cal = Calendar()
    cal.add("prodid", "-//agent-calendar//EN")
    cal.add("version", "2.0")
    cal.add("method", "REQUEST")
    item = FreeBusy()
    uid = uuid4().hex
    item.add("uid", uid)
    item.add("dtstamp", datetime.now(UTC))
    item.add("dtstart", start.astimezone(UTC))
    item.add("dtend", end.astimezone(UTC))
    item.add("organizer", sender)
    item.add("attendee", target)
    cal.add_component(item)
    status, data, _ = client.request("POST", box, cal.to_ical())
    require(status == 200 and len(data) <= 262144, UNKNOWN, 4)
    return reply(data, uid, sender, target, start, end)


def collect(client, emails, start, end, *, partial=False):
    """Preserve the order of targets. Only the matrix accepts unknown columns."""
    if not emails:
        return []
    validate_addresses(emails)
    require(start < end <= start + timedelta(days=33, hours=1))  # Includes buffers.
    try:
        box, sender = outbox(client)
    except Exception:
        if partial:
            return [None] * len(emails)
        raise Problem(UNKNOWN, 4) from None
    targets = ["mailto:" + address for address in emails]
    require(
        all(target.lower() != sender.lower() for target in targets),
        "Для своей занятости опустите адрес.",
    )
    results = []
    for target in targets:
        try:
            rows = query(client, box, sender, target, start, end)
        except Exception:
            # XML, calendar and transport errors may contain private server data.
            if not partial:
                raise Problem(UNKNOWN, 4) from None
            rows = None
        results.append(rows)
    return results
