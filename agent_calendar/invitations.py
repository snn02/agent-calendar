"""Organizer writes. Server scheduling only; never send a separate email."""

import hashlib
import json
from datetime import datetime
from . import Problem, require
from .changes import modify, strong, snapshot
from .events import draft, parse, resource
from .meetings import participants, capabilities, valid_mail, revision
from .profiles import allow_write, root
from copy import deepcopy
from .changes import comparable

UNKNOWN = "Состояние встречи неизвестно. Проверьте get --uid и meeting status. Не повторяйте отправку."
CONFLICT = "Предпросмотр устарел или изменён. Сверьте встречу заново."


def mailbox(value):
    require(
        isinstance(value, str) and valid_mail("mailto:" + value),
        "Нужен один точный адрес электронной почты.",
    )
    return "mailto:" + value


def recipients(e, known):
    org = e.get("ORGANIZER")
    require(
        org
        and not isinstance(org, list)
        and str(org) in known
        and valid_mail(str(org)),
        "Только организатор может менять встречу.",
        3,
    )
    addresses = []
    for person in [org, *participants(e)]:
        require(
            valid_mail(str(person))
            and str(person.params.get("PARTSTAT", "")).upper() != "DELEGATED"
            and str(person.params.get("EMAIL", str(person)[7:])) == str(person)[7:]
            and str(person.params.get("SCHEDULE-AGENT", "SERVER")).upper() == "SERVER"
            and not any(
                k in person.params
                for k in (
                    "SENT-BY",
                    "DELEGATED-TO",
                    "DELEGATED-FROM",
                    "SCHEDULE-FORCE-SEND",
                    "MEMBER",
                )
            )
            and str(person.params.get("CUTYPE", "INDIVIDUAL")).upper() == "INDIVIDUAL",
            "Поддерживаются только индивидуальные участники без делегирования.",
            4,
        )
        if str(person) != str(org):
            require(
                str(person).casefold() not in {v.casefold() for v in known},
                "Проверьте адрес организатора.",
            )
            addresses.append(str(person)[7:])
    require(
        1 <= len(addresses) <= 50
        and len({a.casefold() for a in addresses}) == len(addresses),
        "Нужно от 1 до 50 разных получателей.",
    )
    return sorted(addresses)


def single(cal):
    events = cal.walk("VEVENT")
    require(
        len(events) == 1
        and "METHOD" not in cal
        and all(c.name in ("VEVENT", "VTIMEZONE") for c in cal.subcomponents),
        "Составные объекты не поддерживаются.",
        4,
    )
    e = events[0]
    require(
        not any(
            k in e
            for k in ("RRULE", "EXRULE", "RDATE", "EXDATE", "RECURRENCE-ID", "ATTACH")
        )
        and str(e.get("STATUS", "")).upper() != "CANCELLED"
        and not e.subcomponents,
        "Серии, отменённые встречи, вложения и напоминания исключены.",
        4,
    )
    return e


def properties_for_check(event):
    cleaned = deepcopy(event)
    for person in [cleaned["ORGANIZER"], *participants(cleaned)]:
        for field in ("PARTSTAT", "RSVP", "SCHEDULE-STATUS"):
            person.params.pop(field, None)
    return comparable(cleaned)


def reserve(name):
    folder = root().parent / "sent-meetings"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / name).open("xb"):
            pass
    except FileExistsError:
        raise Problem(
            "Запрос уже отправлялся. Проверьте UID, не повторяйте рассылку.", 4
        ) from None
    except OSError:
        raise Problem("Не удалось защитить запрос от повтора.", 4) from None


def digest(plan):
    return hashlib.sha256(
        json.dumps(
            plan, sort_keys=True, default=datetime.isoformat, allow_nan=False
        ).encode()
    ).hexdigest()


def write(client, path, profile, zone, op, obj, confirm):
    allow_write(client.p)
    require(op in ("create", "update", "cancel") and isinstance(obj, dict))
    fields = {
        "create": {
            "key",
            "start",
            "end",
            "summary",
            "location",
            "description",
            "organizer",
            "attendees",
            "recurrence",
            "optional",
        },
        "update": {"uid", "changes", "scope", "recurrence_id"},
        "cancel": {"uid", "scope", "recurrence_id"},
    }[op]
    require(
        not obj.keys() - fields - ({"confirmation"} if confirm else set()),
        "Неизвестные поля встречи.",
    )
    caps, known = capabilities(client, path)
    require(caps["can_" + op], "Нет подтверждённых прав организатора.", 3)
    from . import series

    context = {}
    etag = None
    before = None
    if op == "create":
        org = mailbox(obj.get("organizer"))
        require(org in known, "Адрес организатора не принадлежит профилю.", 3)
        members = obj.get("attendees")
        require(
            isinstance(members, list) and 1 <= len(members) <= 50,
            "Нужен список адресов.",
        )
        data, _ = draft(
            {
                k: v
                for k, v in obj.items()
                if k not in ("attendees", "organizer", "confirmation", "recurrence", "optional")
            },
            zone,
        )
        cal = parse(data)
        event = single(cal)
        event.add("sequence", 0)
        event.add("organizer", org)
        optional = obj.get("optional", [])
        require(isinstance(optional, list) and all(
            isinstance(a, str) and a in members for a in optional
        ) and len(set(optional)) == len(optional), "Проверьте необязательных участников.")
        for mail in members:
            address = mailbox(mail)
            require(
                address.casefold() not in {v.casefold() for v in known},
                "Организатор не может быть приглашённым.",
            )
            event.add(
                "attendee",
                address,
                parameters={
                    "PARTSTAT": "NEEDS-ACTION",
                    "RSVP": "TRUE",
                    "ROLE": "OPT-PARTICIPANT" if mail in optional else "REQ-PARTICIPANT",
                },
            )
        if "recurrence" in obj:
            series.create(event, obj["recurrence"], zone)
            context = dict(scope="series", result=series.metadata(cal, event))
        uid = str(event["UID"])
        url = resource(path, uid)
        require(
            client.lookup(path, uid) is None,
            "UID уже занят. Проверьте meeting status.",
            4,
        )
        condition = {"If-None-Match": "*"}
    else:
        uid = obj.get("uid")
        require(
            isinstance(uid, str) and uid and len(uid) <= 1024 and uid.isprintable(),
            "Укажите UID.",
        )
        if "scope" in obj or "recurrence_id" in obj:
            from .proposals import validate_source
            found = client.lookup(path, uid, validate_source=validate_source)
        else:
            found = client.lookup(path, uid)
        require(found, "Встреча не найдена.", 4)
        url, cal, etag = found
        require(strong(etag), "Нужен сильный ETag.", 4)
        condition = {"If-Match": etag}
        if "scope" in obj or "recurrence_id" in obj:
            if op == "cancel" and obj.get("scope") != "series":
                require(caps["can_update"], "Нет прав на изменение серии.", 3)
            event, before, context = series.edit(cal, obj, op, zone, known)
        else:
            require(not any("RRULE" in e or "RDATE" in e or "RECURRENCE-ID" in e
                            for e in cal.walk("VEVENT")),
                    "Для серии укажите scope — instance, future или series.", 4)
            event = single(cal)
            before = snapshot(event, zone)
        if op == "update" and not context:
            patch = obj.get("changes")
            require(
                isinstance(patch, dict)
                and patch
                and not patch.keys()
                - {"summary", "description", "location", "start", "end"},
                "Для редактирования задайте тему, место, описание или время.",
            )
            times = {k: v for k, v in patch.items() if k in ("start", "end")}
            require(len(times) in (0, 2), "Для переноса задайте обе границы.")
            draft(
                dict(
                    {
                        "key": "preview",
                        "summary": "Demo",
                        "start": "2027-01-01",
                        "end": "2027-01-02",
                    },
                    **patch,
                ),
                zone,
            )
            if times:
                modify(event, "move", times)
            rest = {k: v for k, v in patch.items() if k not in times}
            if rest:
                modify(event, "update", rest)
            require(before != snapshot(event, zone), "Изменений нет.")
            # A combined time and content edit is one organizer revision.
            previous = revision(event)
            require(previous < 2147483647, "Исчерпан номер версии встречи.", 4)
            event.pop("SEQUENCE", None)
            event.add("sequence", previous + 1)
    recipients_list = recipients(event, known)
    after = None if op == "cancel" else snapshot(event, zone)
    plan = dict(
        **context,
        operation=op,
        profile=profile,
        calendar=client.p["calendar_name"],
        organizer=str(event["ORGANIZER"])[7:],
        recipients=recipients_list,
        optional=sorted(str(a)[7:] for a in participants(event)
                        if a.params.get("ROLE") == "OPT-PARTICIPANT"),
        uid=uid,
        etag=etag,
        before=before,
        after=after,
        sequence=revision(event),
        notification={"create": "invite", "update": "update", "cancel": "cancel"}[op],
    )
    token = digest(
        [
            plan,
            client.p["url"],
            path,
            url,
            {k: v for k, v in obj.items() if k != "confirmation"},
        ]
    )
    if not confirm:
        return dict(preview=True, confirmation=token, **plan)
    require(obj.get("confirmation") == token, CONFLICT, 4)
    delete = op == "cancel" and context.get("scope", "series") == "series"
    payload = b"" if delete else cal.to_ical()
    method = "DELETE" if delete else "PUT"
    reserve(digest(["create", uid]) if op == "create" else token)
    try:
        code, _, _ = client.request(method, url, payload, **condition)
        if code in (200, 201, 204):
            if delete:
                if (
                    client.request("GET", url)[0] == 404
                    and client.lookup(path, uid) is None
                ):
                    return dict(
                        verified=True, uid=uid, cancelled=True, delivery="unconfirmed"
                    )
            else:
                status, body, _ = client.request("GET", url)
                if status == 200:
                    if context:
                        from .proposals import validate_source
                        validate_source(body)
                        actual = parse(body)
                        require("METHOD" not in actual and all(
                            c.name in ("VEVENT", "VTIMEZONE") for c in actual.subcomponents
                        ), UNKNOWN, 5)
                        if series.fingerprint(actual) == series.fingerprint(cal):
                            return dict(verified=True, uid=uid, scope=context["scope"],
                                        sequence=revision(event), cancelled=op == "cancel",
                                        delivery="unconfirmed")
                        raise Problem(UNKNOWN, 5)
                    seen = single(parse(body))
                    if (
                        revision(seen) >= plan["sequence"]
                        and snapshot(seen, zone) == after
                        and properties_for_check(event) == properties_for_check(seen)
                        and str(seen.get("ORGANIZER")) == str(event["ORGANIZER"])
                        and recipients(seen, known) == recipients_list
                    ):
                        return dict(
                            verified=True, uid=uid, sequence=revision(seen),
                            delivery="unconfirmed",
                        )
    except (Exception, KeyboardInterrupt):
        raise Problem(UNKNOWN, 5) from None
    if code == 412:
        raise Problem(CONFLICT, 4)
    raise Problem(UNKNOWN, 5)
