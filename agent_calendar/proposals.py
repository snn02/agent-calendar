"""One attendee COUNTER via iMIP. The calendar connection is read-only throughout."""

from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime, make_msgid
import json
import re
import smtplib
import ssl

from icalendar import Calendar, Event, Timezone

from . import Problem, require
from .changes import strong
from .dav import C, D
from .events import expand
from .invitations import digest, mailbox, reserve
from .meetings import (
    RIGHTS, addresses, link, participants, principal, properties, revision, valid_mail,
)
from .profiles import allow_write, credentials, folder


INVALID = "Не подтверждён единственный активный экземпляр серии с указанными UID и RECURRENCE-ID."
IDENTITY = "Проверьте владельца календаря, участника и адрес организатора."
TRANSPORT = "Нужен профиль agent-mail с разрешённой отправкой через SMTP с TLS."
UNKNOWN = "Итог передачи COUNTER неизвестен. Не отправляйте повторно. Проверьте у организатора."


def unique(pairs):
    require(len(pairs) == len(dict(pairs)), TRANSPORT, 3)
    return dict(pairs)


def account(name):
    """Only the local agent-mail profile controls SMTP endpoint and credentials."""
    require(isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,60}", name))
    try:
        base = folder(28) / "agent-mail"
        path = base / "accounts" / (name + ".json")
        for entry in (base, path.parent, path):
            require(not entry.is_symlink() and not entry.is_junction(), TRANSPORT, 3)
        with path.open("rb") as f:
            raw = f.read(1048577)
        require(len(raw) <= 1048576, TRANSPORT, 3)
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
        modern = not {"mode", "credential_targets", "policy"}.isdisjoint(data)
        require(
            set(data) <= {"mode", "account", "credential_target", "credential_targets",
                          "policy", "imap", "smtp"}
            and (not modern or data.get("mode") == "full")
            and ("credential_targets" in data) != ("credential_target" in data),
            TRANSPORT, 3,
        )
        target = (data["credential_targets"]["smtp"] if "credential_targets" in data
                  else data["credential_target"])
        smtp = data["smtp"]
        server = smtp["server"]
        require(
            set(smtp) == {"server", "port"} and isinstance(server, str)
            and "." in server and len(server) <= 253 and valid_mail("mailto:x@" + server)
            and type(smtp["port"]) is int and 1 <= smtp["port"] <= 65535
            and isinstance(target, str) and target.strip() and target.isprintable()
            and len(target) <= 512 and valid_mail("mailto:" + data["account"]),
            TRANSPORT, 3,
        )
        return dict(sender=data["account"], target=target, **smtp)
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        raise Problem(TRANSPORT, 3) from None


def moment(value):
    require(isinstance(value, str) and "T" in value, "Укажите дату и время ISO со смещением.")
    dt = datetime.fromisoformat(value)
    require(dt.tzinfo and not dt.microsecond, "Нужно время со смещением без долей секунды.")
    return dt.astimezone(UTC)


def utc(dt):
    require(isinstance(dt, datetime) and dt.tzinfo and not dt.microsecond, INVALID, 4)
    return dt.astimezone(UTC)


def active(item):
    status = item.get("STATUS", "CONFIRMED")
    return isinstance(status, str) and status.upper() in ("CONFIRMED", "TENTATIVE")


def validate_source(data):
    # Repeated parameters are lost during iCalendar parsing. Check the actual GET
    # bytes before interpreting permissions, recurrence scope and time zones.
    for line in re.sub(rb"\r?\n[ \t]", b"", data).splitlines():
        field = line.split(b";", 1)[0].strip().upper()
        if field in {b"ATTENDEE", b"ORGANIZER", b"DTSTART", b"DTEND", b"RDATE",
                     b"EXDATE", b"RECURRENCE-ID"}:
            names = re.findall(rb";[ \t]*([A-Z-]+)[ \t]*=", line.upper())
            for key in (b"PARTSTAT", b"SCHEDULE-AGENT", b"CUTYPE", b"EMAIL", b"TZID",
                        b"VALUE", b"RANGE"):
                require(names.count(key) <= 1, INVALID, 4)


def check_dates(event):
    for name in ("DTSTART", "DTEND", "RECURRENCE-ID"):
        if name in event:
            utc(event.decoded(name))
    for name in ("RDATE", "EXDATE"):
        groups = event.get(name, [])
        for group in groups if isinstance(groups, list) else [groups]:
            require(group.dts, INVALID, 4)
            for value in group.dts:
                utc(value.dt)


def instance(cal, uid, rid):
    rows = cal.walk("VEVENT")
    require("METHOD" not in cal and all(e.get("UID") == uid for e in rows), INVALID, 4)
    masters = [e for e in rows if "RECURRENCE-ID" not in e]
    require(len(masters) == 1, INVALID, 4)
    master = masters[0]
    if rid is None:
        require(len(rows) == 1 and active(master)
                and not {"RRULE", "RDATE", "EXRULE", "EXDATE"}.intersection(master),
                "Для серии нужен исходный recurrence_id.", 4)
        start, end = utc(master.start), utc(master.end)
        require(start < end, INVALID, 4)
        return master, master, start, end
    require(
        ("RRULE" in master or "RDATE" in master)
        and active(master)
        and "EXRULE" not in master,
        INVALID, 4,
    )
    check_dates(master)
    exceptions = {}
    for row in rows:
        if row is master:
            continue
        check_dates(row)
        key = utc(row.decoded("RECURRENCE-ID"))
        require(
            key not in exceptions and "RANGE" not in row["RECURRENCE-ID"].params
            and not {"RRULE", "RDATE", "EXDATE", "EXRULE"}.intersection(row),
            INVALID, 4,
        )
        exceptions[key] = row
    # Match the original start, even when a detached exception moved to a different day.
    base = Calendar()
    base.add("version", "2.0")
    base.add("prodid", "-//agent-calendar//EN")
    for comp in cal.subcomponents:
        if comp is master or comp.name == "VTIMEZONE":
            base.add_component(comp)
    matches = [
        r for r in expand(base.to_ical(), rid, rid + timedelta(seconds=1), master.start.tzinfo)
        if r["start"] == rid and r["uid"] == uid
    ]
    require(len(matches) == 1, INVALID, 4)
    item = exceptions.get(rid, master)
    require(active(item), INVALID, 4)
    if item is master:
        start, end = rid, matches[0]["end"]
    else:
        start, end = utc(item.start), utc(item.end)
    require(start < end, INVALID, 4)
    return master, item, start, end


def identity(client, path, sender, organizer, master, item):
    who, pr = principal(client)
    info = properties(client, path, RIGHTS)
    owner = link(client, info, D + "owner")
    mine = {s.lower() for s in addresses(pr) if valid_mail(s)}
    require(
        owner and owner.rstrip("/") == who.rstrip("/")
        and info[D + "resourcetype"].find(C + "calendar") is not None
        and sender.lower() in mine and organizer.lower() not in mine,
        IDENTITY, 3,
    )
    for event in (master, item):
        org = event.get("ORGANIZER")
        require(isinstance(org, str) and org.isascii() and org.lower() == organizer.lower(),
                IDENTITY, 3)
        own = [a for a in participants(event) if str(a).lower() in mine]
        require(len(own) == 1 and str(own[0]).lower() == sender.lower(), IDENTITY, 3)
        for person in (org, own[0]):
            params = person.params
            state = params.get("PARTSTAT", "NEEDS-ACTION")
            agent = params.get("SCHEDULE-AGENT", "SERVER")
            require(
                not {"SENT-BY", "DELEGATED-TO", "DELEGATED-FROM", "MEMBER"}.intersection(params)
                and isinstance(state, str)
                and state.upper() in ("NEEDS-ACTION", "ACCEPTED", "TENTATIVE", "DECLINED")
                and str(params.get("CUTYPE", "INDIVIDUAL")).upper() == "INDIVIDUAL"
                and str(params.get("EMAIL", person[7:])).lower() == person[7:].lower()
                and isinstance(agent, str) and agent.upper() in ("SERVER", "CLIENT"),
                IDENTITY, 3,
            )


def message(plan, master):
    cal = Calendar()
    cal.add("prodid", "-//agent-calendar//EN")
    cal.add("version", "2.0")
    cal.add("method", "COUNTER")
    event = Event()
    now = datetime.now(UTC).replace(microsecond=0)
    event.add("dtstamp", now)
    for key in ("uid", "sequence", "summary"):
        event.add(key, plan[key])
    rid = plan["recurrence_id"]
    tzid = master["DTSTART"].params.get("TZID")
    if rid is not None and tzid:
        require(isinstance(tzid, str) and tzid.isprintable() and len(tzid) <= 128, INVALID, 4)
        local = rid.astimezone(master.start.tzinfo)
        zone = Timezone.from_tzinfo(
            local.tzinfo, tzid=tzid, first_date=local.date() - timedelta(days=370),
            last_date=local.date() + timedelta(days=370),
        )
        cal.add_component(zone)
        event.add("recurrence-id", local, parameters={"TZID": tzid})
    elif rid is not None:
        event.add("recurrence-id", rid)
    event.add("dtstart", plan["start"])
    event.add("dtend", plan["end"])
    event.add("organizer", mailbox(plan["organizer"]))
    event.add("attendee", mailbox(plan["attendee"]))
    if plan["comment"]:
        event.add("comment", plan["comment"])
    cal.add_component(event)
    raw = cal.to_ical()
    require(len(raw) <= 65536, INVALID, 4)
    check = Calendar.from_ical(raw)
    seen, = check.walk("VEVENT")
    require(
        check.get("METHOD") == "COUNTER" and not any(e.errors for e in check.walk())
        and seen["UID"] == plan["uid"] and (
            ("RECURRENCE-ID" not in seen) if rid is None
            else utc(seen.decoded("RECURRENCE-ID")) == rid
        )
        and revision(seen) == plan["sequence"] and utc(seen.start) == plan["start"]
        and utc(seen.end) == plan["end"] and not seen.subcomponents
        and not {"RRULE", "RDATE", "EXDATE"}.intersection(seen)
        and seen["ORGANIZER"] == mailbox(plan["organizer"])
        and participants(seen) == [mailbox(plan["attendee"])],
        INVALID, 4,
    )
    msg = EmailMessage(policy=SMTP)
    msg["From"] = plan["attendee"]
    msg["To"] = plan["organizer"]
    msg["Subject"] = "Предложение нового времени: " + plan["summary"]
    msg["Date"] = format_datetime(now)
    msg["Message-ID"] = make_msgid(domain=plan["attendee"].partition("@")[2])
    msg.set_content(raw, maintype="text", subtype="calendar", cte="base64",
                    params={"method": "COUNTER", "charset": "UTF-8", "component": "VEVENT"})
    return msg.as_bytes()


def transmit(config, target, payload, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_default_certs()
    user, password = credentials({"credential_target": config["target"]})
    require(user.lower() == config["sender"].lower(), IDENTITY, 3)
    client = None
    try:
        try:
            client = smtplib.SMTP_SSL(config["server"], config["port"], timeout=25, context=ctx)
            code, _ = client.login(config["sender"], password)
            require(code == 235, "SMTP не подтвердил вход.", 3)
            code, _ = client.mail(config["sender"])
            require(code == 250, "SMTP не принял отправителя.", 4)
            code, _ = client.rcpt(target)
            require(code == 250, "SMTP не подтвердил точного получателя без переадресации.", 4)
        except (OSError, smtplib.SMTPException):
            raise Problem("Ошибка подключения SMTP с TLS или входа. COUNTER не передан.", 4) from None
        reserve(key)
        try:
            code, _ = client.data(payload)
        except smtplib.SMTPDataError as exc:
            require(400 <= exc.smtp_code < 600, UNKNOWN, 5)
            code = exc.smtp_code
        except (Exception, KeyboardInterrupt):
            raise Problem(UNKNOWN, 5) from None
        if 400 <= code < 600:
            raise Problem(f"SMTP отклонил COUNTER (код {code}). Автоповтора нет.", 4)
        require(code == 250, UNKNOWN, 5)
    finally:
        if client:
            try:
                client.close()
            except Exception:
                pass


def propose(client, path, profile, obj, confirm):
    allow_write(client.p)
    keys = {"uid", "start", "end", "organizer", "mail_account"}
    require(isinstance(obj, dict) and keys <= obj.keys()
            and not obj.keys() - keys - {"comment", "recurrence_id"} - ({"confirmation"} if confirm else set()),
            "Нужны uid, start, end, organizer и mail_account. Для серии укажите recurrence_id.")
    require(not confirm or isinstance(obj.get("confirmation"), str), "Нужен confirmation.")
    uid = obj["uid"]
    require(isinstance(uid, str) and uid.strip() and uid.isprintable() and len(uid) <= 1024)
    rid = moment(obj["recurrence_id"]) if "recurrence_id" in obj else None
    start, end = (moment(obj[k]) for k in ("start", "end"))
    require(start < end and start > datetime.now(UTC), "Укажите будущий интервал.")
    comment = obj.get("comment", "")
    require(isinstance(comment, str) and len(comment) <= 512 and (not comment or comment.isprintable()))
    organizer = mailbox(obj["organizer"])
    config = account(obj["mail_account"])
    sender = mailbox(config["sender"])
    found = client.lookup(path, uid, validate_source=validate_source)
    require(found, "Встреча не найдена.", 4)
    url, cal, etag = found
    require(strong(etag), "Нужен сильный ETag.", 4)
    master, item, old_start, old_end = instance(cal, uid, rid)
    identity(client, path, sender, organizer, master, item)
    require(old_end > datetime.now(UTC), "Экземпляр встречи уже завершился.")
    require((start, end) != (old_start, old_end), "Предложите другое время.")
    summary = item.get("SUMMARY", master.get("SUMMARY", ""))
    require(isinstance(summary, str) and len(summary) <= 512 and (not summary or summary.isprintable()))
    plan = dict(
        operation="propose", method="COUNTER", transport="imip-smtp-tls",
        profile=profile, mail_account=obj["mail_account"], uid=uid, recurrence_id=rid,
        sequence=revision(item) if "SEQUENCE" in item else revision(master),
        summary=str(summary), organizer=organizer[7:], attendee=sender[7:],
        original_start=old_start, original_end=old_end, start=start, end=end,
        comment=comment, calendar_changed=False,
    )
    token = digest([plan, client.p["url"], path, url, etag, config])
    payload = message(plan, master)
    if not confirm:
        return dict(preview=True, confirmation=token, sent=False, **plan)
    require(obj["confirmation"] == token, "План изменился. Повторите предпросмотр.", 4)
    key = digest(["COUNTER", uid, rid, sender.lower(), organizer.lower(), start, end])
    transmit(config, plan["organizer"], payload, key)
    return dict(smtp_code=250, smtp_accepted=True, delivery="unconfirmed",
                organizer_decision="unknown", **plan)
