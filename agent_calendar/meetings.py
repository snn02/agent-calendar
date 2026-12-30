"""CalDAV scheduling discovery and attendee responses (RFC 6638)."""

import re
from . import require
from .dav import C, D

RIGHTS = "<d:resourcetype/><d:current-user-privilege-set/><d:owner/>"
STATES = {"NEEDS-ACTION", "ACCEPTED", "DECLINED", "TENTATIVE", "DELEGATED"}


def properties(client, path, fields):
    rows = client.prop(path, fields)
    require(len(rows) == 1, "Нет однозначного ответа DAV.", 4)
    href, fields = rows[0]
    require(
        href and client.path(href).rstrip("/") == path.rstrip("/"),
        "Сервер вернул другой ресурс.",
        4,
    )
    return fields


def link(client, props, key):
    if key not in props:
        return None
    values = props[key].findall(D + "href")
    require(len(values) == 1 and values[0].text, "Неоднозначная ссылка DAV.", 4)
    return client.path(values[0].text)


def addresses(pr):
    if C + "calendar-user-address-set" not in pr:
        return set()
    return {
        x.text
        for x in pr[C + "calendar-user-address-set"].findall(D + "href")
        if x.text and x.text.isprintable()
    }


def principal(client):
    base = properties(client, client.start, "<d:current-user-principal/>")
    who = link(client, base, D + "current-user-principal")
    require(who, "Сервер не определил пользователя.", 4)
    return who, properties(
        client,
        who,
        "<c:calendar-user-address-set/><c:schedule-inbox-URL/><c:schedule-outbox-URL/>",
    )


def privileges(props):
    return {
        el.tag
        for r in props.get(D + "current-user-privilege-set", [])
        if r.tag == D + "privilege"
        for el in r
    }


def valid_mail(uri):
    if not uri.startswith("mailto:") or len(uri) > 261:
        return False
    local, _, domain = uri[7:].partition("@")
    return bool(
        len(local) <= 64
        and re.fullmatch(r"[a-zA-Z0-9_+-]+(?:\.[a-zA-Z0-9_+-]+)*", local)
        and domain
        and all(
            re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
            for label in domain.split(".")
        )
    )


def capabilities(client, path):
    code, _, dav = client.request("OPTIONS", path)
    require(200 <= code < 300, "Не удалось проверить возможности календаря.", 4)
    auto = "calendar-auto-schedule" in {tag.strip().lower() for tag in dav.split(",")}
    who, pr = principal(client)
    own = properties(client, path, RIGHTS)
    kind = own.get(D + "resourcetype")
    require(
        kind is not None and kind.find(C + "calendar") is not None,
        "Не подтверждён тип календаря.",
        4,
    )
    owner = link(client, own, D + "owner")
    mine = bool(owner and owner.rstrip("/") == who.rstrip("/"))
    rights = privileges(own)
    writable = not client.p.get("read_only", False)

    def allows(name):
        return bool(rights & {D + "all", D + "write", D + name})

    def box(side):
        target = link(client, pr, C + "schedule-" + side + "-URL")
        if not target:
            return set()
        info = properties(client, target, RIGHTS)
        kind = info.get(D + "resourcetype")
        owner = link(client, info, D + "owner")
        if owner and owner.rstrip("/") != who.rstrip("/"):
            return set()
        if kind is None or kind.find(C + "schedule-" + side) is None:
            return set()
        return privileges(info)

    out = box("outbox")
    inbox = box("inbox")
    send = bool(out & {D + "all", C + "schedule-send", C + "schedule-send-invite"})
    receive = bool(
        inbox & {D + "all", C + "schedule-deliver", C + "schedule-deliver-reply"}
    )
    known = addresses(pr)
    mail = any(valid_mail(s) for s in known)
    ok = auto and mine and writable and send and mail
    return dict(
        auto_schedule=auto,
        owner=mine,
        has_email=mail,
        send_invite=send,
        receive_reply=receive,
        read_only=not writable,
        can_create=ok and allows("bind"),
        can_update=ok and allows("write-content"),
        can_cancel=ok and allows("unbind"),
        can_respond=auto and mine and writable and mail and allows("write-content")
        and bool(out & {D + "all", C + "schedule-send", C + "schedule-send-reply"}),
    ), known


def participants(event):
    values = event.get("ATTENDEE", [])
    return values if isinstance(values, list) else [values]


def response(a):
    state = str(a.params.get("PARTSTAT", "NEEDS-ACTION")).upper()
    return dict(
        address=str(a),
        name=str(a.params.get("CN", "")),
        partstat=state if state in STATES else "UNKNOWN",
        rsvp=str(a.params.get("RSVP", "FALSE")).upper() == "TRUE",
        schedule_status=str(a.params.get("SCHEDULE-STATUS", "")) or None,
    )


def revision(event):
    value = event.get("SEQUENCE", 0)
    require(
        isinstance(value, int) and 0 <= value <= 2147483647,
        "Некорректная версия встречи.", 4,
    )
    return int(value)


def pending(client, path, a, b, zone):
    who, pr = principal(client)
    owner = link(client, properties(client, path, RIGHTS), D + "owner")
    mine = {s.lower() for s in addresses(pr) if valid_mail(s)}
    require(mine and owner and owner.rstrip("/") == who.rstrip("/"),
            "Нельзя подтвердить адрес или владельца календаря.", 3)
    return dict(items=client.read(path, a, b, zone, pending_for=mine))


def status(client, path, uid):
    require(
        isinstance(uid, str) and uid.strip() and len(uid) <= 1024 and uid.isprintable(),
        "Нужен UID встречи.",
    )
    found = client.lookup(path, uid)
    require(found, "Встреча не найдена.", 4)
    _, cal, etag = found
    events = cal.walk("VEVENT")
    masters = [e for e in events if "RECURRENCE-ID" not in e]
    require(len(masters) == 1, "Неоднозначная основная запись.", 4)
    event = masters[0]
    org = event.get("ORGANIZER")
    require(
        org and not isinstance(org, list) and participants(event),
        "Нет однозначного организатора или участников.",
        4,
    )
    known = addresses(principal(client)[1])
    extra = {}
    if "RRULE" in event or "RDATE" in event:
        from .series import metadata
        extra["series"] = metadata(cal, event)
        exceptions = [e for e in events if "RECURRENCE-ID" in e]
        for info, exception in zip(extra["series"]["exceptions"], exceptions, strict=True):
            info["attendees"] = [response(a) for a in participants(exception)]
    return dict(
        uid=uid,
        etag=etag,
        sequence=revision(event),
        organizer=str(org),
        is_organizer=str(org) in known if known else None,
        recurring=len(events) > 1
        or any(k in event for k in ("RRULE", "RDATE", "EXRULE", "EXDATE")),
        attendees=[dict(response(a), role=str(a.params.get("ROLE", "REQ-PARTICIPANT")))
                   for a in participants(event)],
        **extra,
    )
