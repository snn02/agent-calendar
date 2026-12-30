"""Attendee replies and organizer roster edits with one conditional PUT."""
from copy import deepcopy

from . import Problem, require
from .changes import strong, comparable
from .events import parse
from .invitations import (CONFLICT, UNKNOWN, digest, mailbox, reserve, single,
                          recipients)
from .meetings import participants, response, revision, capabilities
from .profiles import allow_write
from .proposals import identity, validate_source, moment
from .series import inspect, occurrence, bump, metadata

ROLES = {"required": "REQ-PARTICIPANT", "optional": "OPT-PARTICIPANT"}


def roster(event, obj, known):
    previous = recipients(event, known)
    org = str(event["ORGANIZER"])
    attendees = {str(a)[7:]: a for a in participants(event) if str(a) != org}
    remove = obj.get("remove", [])
    require(isinstance(remove, list) and all(isinstance(s, str) and s in attendees for s in remove)
            and len(remove) == len(set(remove)), "Проверьте исключаемые адреса.")
    roles = {}
    for key in ROLES:
        values = obj.get(key, [])
        require(isinstance(values, list) and len(values) <= 50)
        for mail in values:
            mailbox(mail)
            require(mail not in roles and mail not in remove
                    and mail.casefold() not in {s[7:].casefold() for s in known},
                    "Проверьте роли и список участников.")
            roles[mail] = ROLES[key]
    require(len({v.casefold() for v in set(roles) | set(previous)}) == len(set(roles) | set(previous)),
            "Неоднозначный адрес участника.")
    added, changed = [], []
    keep = [a for a in participants(event) if str(a) == org or str(a)[7:] not in remove]
    event.pop("ATTENDEE")
    for a in keep:
        event.add("ATTENDEE", a, encode=False)
    for mail, role in roles.items():
        if mail not in attendees:
            event.add("ATTENDEE", mailbox(mail), parameters={
                "ROLE": role, "PARTSTAT": "NEEDS-ACTION", "RSVP": "TRUE"})
            added.append(mail)
            changed.append(dict(address=mail, before=None, after=role))
        else:
            person = attendees[mail]
            old = str(person.params.get("ROLE", "REQ-PARTICIPANT")).upper()
            require(old in ROLES.values(), "Неподдерживаемая роль участника.", 4)
            if role != old:
                changed.append(dict(address=mail, before=old, after=role))
                person.params["ROLE"] = role
    require(added or changed or remove, "Состав участников не изменился.")
    current = recipients(event, known)
    return dict(added=added, removed=remove, roles=changed,
                recipients=sorted(set(previous) | set(current)))


def respond(event, obj, known):
    owner = [a for a in participants(event) if str(a).lower() in known]
    require(len(owner) == 1, "Не подтверждён приглашённый участник.", 3)
    person = owner[0]
    previous = response(person)["partstat"]
    answer = obj.get("partstat")
    require(answer in ("ACCEPTED", "TENTATIVE", "DECLINED"), "Проверьте partstat.")
    person.params["PARTSTAT"] = answer
    person.params["RSVP"] = "FALSE"
    return previous


def checked(cal):
    # Allow status reports and timestamps to change, preserve all participation decisions.
    require("METHOD" not in cal and all(c.name in ("VEVENT", "VTIMEZONE")
            for c in cal.subcomponents), UNKNOWN, 5)
    result = []
    for event in deepcopy(cal).walk("VEVENT"):
        for person in [event["ORGANIZER"], *participants(event)]:
            person.params.pop("SCHEDULE-STATUS", None)
        result.append((comparable(event), revision(event)))
    return sorted(result)


def change(client, path, profile, action, obj, confirm):
    allow_write(client.p)
    reply = action == "respond"
    fields = ({"organizer", "attendee", "partstat", "recurrence_id"} if reply
              else set(ROLES) | {"remove"})
    require(isinstance(obj, dict) and not obj.keys() - fields - {"scope", "uid"}
            - ({"confirmation"} if confirm else set()))
    uid = obj.get("uid")
    require(isinstance(uid, str) and uid.strip() and uid.isprintable() and len(uid) <= 1024)
    caps, known = capabilities(client, path)
    require(caps["can_respond" if reply else "can_update"], "Недостаточно прав.", 3)
    found = client.lookup(path, uid, validate_source=validate_source)
    require(found, "Встреча не найдена.", 4)
    url, original, etag = found
    require(strong(etag), "Нужен сильный ETag.", 4)
    cal = deepcopy(original)
    events = cal.walk("VEVENT")
    require(all(e.get("UID") == uid for e in events), "Проверьте UID.", 4)
    recurring = any(set(e).intersection({"RRULE", "RDATE", "RECURRENCE-ID"}) for e in events)
    scope = obj.get("scope")
    rid = None
    if reply:
        sender, org = mailbox(obj.get("attendee")), mailbox(obj.get("organizer"))
        known_org = {org}
    else:
        known_org = known
    if recurring:
        require(scope == "series" or (reply and scope == "instance"),
                "Уточните область действия для серии.")
        master, overrides = inspect(cal, uid, known_org)
    else:
        require("scope" not in obj, "У одиночной встречи нет scope.")
        master = single(cal)
    require((scope == "instance") == ("recurrence_id" in obj))
    plan = dict(operation=action, profile=profile, calendar=client.p["calendar_name"],
                uid=uid, etag=etag, scope=scope, summary=str(master.get("SUMMARY", "")),
                organizer=str(master.get("ORGANIZER", ""))[7:], start=master.start.isoformat())
    if recurring:
        plan["series"] = metadata(cal, master)
    if reply:
        for event in events:
            identity(client, path, sender, org, master, event)
            recipients(event, known_org)
        if scope == "instance":
            rid = moment(obj["recurrence_id"])
            target = occurrence(cal, master, overrides, rid)
            require("RANGE" not in target["RECURRENCE-ID"].params,
                    "Нельзя менять только границу диапазона.", 4)
            if rid not in overrides:
                cal.add_component(target)
            events = [target]
            plan.update(recurrence_id=rid, start=target.start.isoformat(),
                        summary=str(target.get("SUMMARY", "")))
        before = [respond(e, obj, {a.lower() for a in known}) for e in events]
        require(any(s != obj["partstat"] for s in before), "Этот ответ уже указан.")
        plan.update(before=before, partstat=obj["partstat"], attendee=sender[7:],
                    recipients=[org[7:]], notification="reply")
    else:
        seq = max(revision(e) for e in events)
        diffs = [roster(e, obj, known) for e in events]
        require(all(d == diffs[0] for d in diffs), "Исключения имеют разные роли.", 4)
        for e in events:
            bump(e, seq)
        plan.update(**diffs[0], sequence=seq + 1, notification="invite/update/cancel")
    body = cal.to_ical()
    token = digest([plan, client.p["url"], path, url,
                    {k: v for k, v in obj.items() if k != "confirmation"}])
    if not confirm:
        return dict(preview=True, confirmation=token, **plan)
    require(obj.get("confirmation") == token, CONFLICT, 4)
    reserve(token)
    try:
        code = client.request("PUT", url, body, **{"If-Match": etag})[0]
        if code in (200, 201, 204):
            status, received, _ = client.request("GET", url)
            if status == 200:
                validate_source(received)
                if checked(parse(received)) == checked(cal):
                    return dict(verified=True, delivery="unconfirmed", **plan)
    except (Exception, KeyboardInterrupt):
        raise Problem(UNKNOWN, 5) from None
    raise Problem(CONFLICT if code == 412 else UNKNOWN, 4 if code == 412 else 5)
