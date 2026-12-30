import argparse
from contextlib import ExitStack
import json
import logging
import re
import sys
import warnings
from datetime import datetime, UTC, date, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from . import __version__, Problem, require
from .profiles import setup, manage, profile, allow_write
from .period import bounds
from .profiles import configured
from . import meetings
from .changes import change, validate
from .schedule import (
    conflicts,
    excluded,
    padded,
    instant,
    occupied,
    windows,
    intervals,
    categories,
    agenda,
)
from .dav import Client, resolve
from .transport import ReadBudget
from .events import item, draft, create, readback, resource


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise Problem("Проверьте параметры. Используйте --help для выбранной команды.")


def parser():
    p = Parser(
        prog="agent-calendar",
        description="CalDAV для Windows. Начните с profiles или setup.",
        epilog=(
            "agent-calendar view week --profile demo --date 2027-01-11. "
            "Для безопасного чтения CLI делает до двух повторов на команду. "
            "При сетевом сбое см. stage и attempts в JSON stderr."
        ),
    )
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, label in [
        ("profiles", "Локальные профили agent-calendar"),
        ("setup", "Мастер нового подключения"),
        ("check", "Проверить выбранный календарь"),
        ("meeting", "Встречи организатора и предложение времени участником"),
        ("calendars", "Найти доступные календари"),
        ("people", "Поиск по видимым календарям и адреса их владельцев"),
        ("availability", "Матрица занятости по интервалам"),
        ("snapshot", "Локальные снимки календаря под защитой Windows"),
        ("changes", "Сравнить календарь с локальным снимком"),
        ("view", "Повестка дня, недели или месяца"),
        ("display", "Данные календаря для показа агентом"),
        ("list", "События за период"),
        ("busy", "Занятость владельца или коллеги"),
        ("conflicts", "Пересечения занятости по профилям"),
        ("free", "Общие свободные окна"),
        ("update", "Изменить поля одиночного события по UID"),
        ("move", "Перенести одиночное событие по UID"),
        ("delete", "Удалить одно событие по UID"),
        ("add", "Проверить или создать событие"),
        ("book", "Поставить в свободное окно"),
        ("get", "Прочитать событие по UID или ключу"),
        ("search", "Отобрать события по периоду и фильтрам"),
        ("categories", "Интервалы по категориям для анализа"),
    ]:
        q = sub.add_parser(name, help=label, description=label)
        q.add_argument(
            "--json", action="store_true", help="JSON (по умолчанию, кроме view)"
        )
        if name == "profiles":
            q.add_argument(
                "action",
                nargs="?",
                choices=("list", "show", "edit", "delete"),
                default="list",
            )
            q.add_argument("--profile")
            q.add_argument("--access", choices=("read", "write"))
            q.add_argument("--timezone", help="Часовой пояс IANA")
            q.add_argument(
                "--confirm", action="store_true", help="Применить изменение профиля"
            )
        if name == "setup":
            q.add_argument(
                "--read-only", action="store_true", help="Ограничить профиль чтением"
            )
            q.add_argument(
                "--from-profile", help="Использовать существующий локальный профиль для нового календаря"
            )
        if name in ("profiles", "setup"):
            continue
        select = q.add_mutually_exclusive_group(
            required=name in ("add", "book", "move", "update", "delete")
        )
        select.add_argument("--profile", help="Имя из profiles")
        select.add_argument(
            "--role",
            choices=("planning", "actuals"),
            help="Роль из settings.json. При чтении по умолчанию planning",
        )
        if name == "meeting":
            q.add_argument(
                "action",
                choices=("capabilities", "status", "create", "update", "cancel", "propose",
                         "pending", "respond", "participants"),
                help="create с recurrence, update/cancel со scope instance, future или series, propose через iMIP",
            )
            q.add_argument(
                "--input",
                choices=["-"],
                help="JSON через stdin для create, update, cancel, propose, respond и participants",
            )
            q.add_argument(
                "--confirm-notifications",
                action="store_true",
                help="Разрешить отправку при совпадении confirmation",
            )
            q.add_argument("--uid", help="UID встречи для status")
            q.add_argument("--from", dest="pending_start", help="Начало периода pending")
            q.add_argument("--to", dest="pending_end", help="Конец pending, исключается")
        if name == "get":
            identity = q.add_mutually_exclusive_group(required=True)
            identity.add_argument("--key", help="Ключ создания agent-calendar")
            identity.add_argument("--uid", help="Точный UID из list или search")
        if name == "search":
            for key, help_text in (
                ("text", "Фрагмент заголовка, описания или места"),
                ("category", "Точная основная категория"),
                ("project", "Точное название проекта"),
                ("participant", "Фрагмент имени или адреса участника"),
            ):
                q.add_argument("--" + key, help=help_text)
        if name == "display":
            q.add_argument(
                "--compare",
                action="store_true",
                help="Обе настроенные роли, в зоне planning",
            )
        if name == "people":
            q.add_argument("action", choices=("search", "show"))
            q.add_argument("--name", required=True)
        if name == "free":
            q.add_argument(
                "--ignore-uid",
                help="Исключить одно своё событие при подборе времени для переноса",
            )
        if name == "snapshot":
            q.add_argument("action", choices=("create", "list", "delete"))
            q.add_argument("--from", dest="snapshot_start", help="Начало периода")
            q.add_argument("--to", dest="snapshot_end", help="Конец, исключается")
            q.add_argument("--ttl-days", type=int, help="Срок хранения от 1 до 30 дней")
            q.add_argument(
                "--confirm",
                action="store_true",
                help="Сохранить или удалить локальный снимок",
            )
        if name in ("snapshot", "changes"):
            q.add_argument(
                "--id",
                required=name == "changes",
                help="Идентификатор локального снимка",
            )
        if name == "view":
            q.add_argument("view", choices=["day", "week", "month"])
            q.add_argument("--date", help="YYYY-MM-DD, по умолчанию сегодня")
        if name in (
            "list",
            "display",
            "availability",
            "search",
            "busy",
            "free",
            "book",
            "categories",
            "conflicts",
        ):
            q.add_argument(
                "--from", dest="start", required=True, help="Дата или ISO со смещением"
            )
            q.add_argument(
                "--to", dest="end", required=True, help="Исключительная граница"
            )
        if name in ("calendars", "busy"):
            selector = q.add_mutually_exclusive_group() if name == "busy" else q
            selector.add_argument("--name", help="Имя или часть названия календаря")
            if name == "busy":
                selector.add_argument(
                    "--email", help="Запрос VFREEBUSY по точному адресу, до 31 дня"
                )
        if name in ("book", "free", "conflicts"):
            q.add_argument(
                "--also",
                action="append",
                default=[],
                help="Дополнительный профиль для чтения, повторяемый",
            )
        if name == "availability":
            q.add_argument("--repeat", choices=["weekly"], help="Общие окна в полных местных днях")
            q.add_argument("--interval", type=int, help="Каждые N недель, от 1 до 12")
            q.add_argument("--step", type=int, help="Шаг поиска в минутах для --repeat")
        if name in ("book", "free", "availability"):
            q.add_argument(
                "--buffer-before",
                type=int,
                default=0,
                help="Минуты до занятых интервалов",
            )
            q.add_argument(
                "--buffer-after",
                type=int,
                default=0,
                help="Минуты после занятых интервалов",
            )
            q.add_argument(
                "--exclude",
                action="append",
                default=[],
                help="Ежедневно ЧЧ:ММ-ЧЧ:ММ или начало/конец ISO, повторяемый",
            )
            q.add_argument(
                "--with",
                dest="people",
                action="append",
                default=[],
                help="Имя коллеги, повторяемый",
            )
            q.add_argument(
                "--with-email",
                dest="emails",
                action="append",
                default=[],
                help="Запрос VFREEBUSY по точному адресу, повторяемый, до 31 дня",
            )
            q.add_argument("--hours", default="09:00-18:00")
            q.add_argument(
                "--weekdays", action="store_true", help="Только понедельник–пятница"
            )
            q.add_argument("--minutes", type=int, required=True)
        if name in ("add", "book", "update", "move", "delete"):
            q.add_argument(
                "--input",
                required=True,
                choices=["-"],
                help="Объект события из stdin UTF-8",
            )
            q.add_argument("--confirm", action="store_true", help="Разрешить запись")
        if name == "book":
            q.add_argument(
                "--at", help="Начало из предпросмотра, обязательно с --confirm"
            )
    return p


def unique(pairs):
    require(len(pairs) == len(dict(pairs)), "Повторяющееся поле JSON.")
    return dict(pairs)


def payload():
    require(not sys.stdin.isatty(), "Передайте JSON через канал stdin.")
    data = sys.stdin.buffer.read(65537)
    require(len(data) <= 65536, "Лимит JSON 64 КиБ.")
    return json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique)


def run(args):
    with ExitStack() as stack:
        return _run(args, stack)


def _run(args, stack):
    cmd = args.cmd
    if cmd in ("snapshot", "changes"):
        from .snapshots import prune

        prune(datetime.now(UTC))
    if cmd == "setup":
        return setup(args.from_profile, args.read_only), UTC
    if cmd == "profiles":
        return manage(args), UTC
    if cmd == "meeting":
        writing = args.action in ("create", "update", "cancel", "propose", "respond", "participants")
        require((args.action == "pending") == (args.pending_start is not None)
                == (args.pending_end is not None), "Укажите --from и --to только для pending.")
        if args.action == "pending":
            args.start, args.end = args.pending_start, args.pending_end
        require(
            writing == (args.input == "-")
            and (writing or not args.confirm_notifications),
            "Проверьте --input и --confirm-notifications.",
        )
        if writing:
            require(
                args.profile or args.role == "planning",
                "Для встречи укажите профиль или роль planning.",
            )
    if cmd == "display":
        require(
            not args.compare or (args.profile is None and args.role != "actuals"),
            "--compare использует только настроенные роли.",
        )
        display_role = args.role or ("selected" if args.profile else "planning")
    if args.profile is None:
        args.profile, p = configured(args.role or "planning")
    else:
        p = profile(args.profile)
    if cmd == "meeting":
        require(
            (args.action == "status") == (args.uid is not None),
            "Укажите --uid только для status.",
        )
    if cmd in ("add", "book", "update", "move", "delete") and args.confirm:
        allow_write(p)
    zone = ZoneInfo(p["timezone"])
    if cmd == "view":
        day = date.fromisoformat(args.date) if args.date else datetime.now(zone).date()
        a, b = [t.astimezone(UTC) for t in bounds(day, args.view, p["timezone"])]
    if hasattr(args, "start"):
        a, b = instant(args.start, zone), instant(args.end, zone)
        require(
            a < b <= a + timedelta(days=367), "Проверьте границы периода (до 367 дней)."
        )
    if cmd in ("free", "book", "availability"):
        require(
            0 <= args.buffer_before <= 1440 and 0 <= args.buffer_after <= 1440,
            "Буфер от 0 до 1440 минут.",
        )
        before, after = (
            timedelta(minutes=args.buffer_before),
            timedelta(minutes=args.buffer_after),
        )
        blocks = list(excluded(args.exclude, a, b, zone))
        require(len(args.people) + len(args.emails) <= 20, "До 20 коллег за один поиск.")
        # Repeated slots check each wall-clock boundary separately, including DST gaps.
        limit = a if getattr(args, "repeat", None) else b
        list(windows([], a, limit, zone, args.hours, args.minutes, args.weekdays))
    emails = getattr(args, "emails", [])
    if cmd == "busy" and args.email is not None:
        emails = [args.email]
    if emails:
        from .freebusy import validate as validate_targets

        validate_targets(emails, a, b)
    if cmd == "add":
        data, event = draft(payload(), zone)
        if not args.confirm:
            return dict(preview=True, event=event), zone
    if cmd == "book":
        require(
            not args.confirm or args.at, "Для записи укажите --at из предпросмотра."
        )
        at = instant(args.at, zone) if args.at else None
        obj = payload()
        duration = timedelta(minutes=args.minutes)
        draft(obj, zone, (a, a + duration))
    if cmd == "search":
        require(
            all(
                x is None or x.strip()
                for x in (args.text, args.category, args.project, args.participant)
            ),
            "Пустой фильтр.",
        )
    if cmd == "get" and args.key is not None:
        require(re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", args.key))
    if cmd in ("update", "move", "delete"):
        obj = payload()
        validate(cmd, obj, args.confirm)
    extras = {}
    if cmd in ("book", "free", "conflicts"):
        requested = [args.profile, *args.also]
        require(
            len(args.also) <= 20
            and len(set(n.casefold() for n in requested)) == len(requested),
            "Укажите до 20 различных дополнительных профилей.",
        )
        extras = {n: profile(n) for n in args.also}
    # Only standalone reads may retry. A write command has no budget, even for
    # its preflight and verification. VFREEBUSY sends a POST and is excluded.
    read_only = (
        cmd in {"check", "calendars", "people", "list", "view", "search", "get",
                "display", "busy", "free", "categories", "conflicts", "availability"}
        or (cmd == "meeting" and args.action in {"status", "capabilities", "pending"})
    ) and not emails
    budget = ReadBudget() if read_only else None

    def open_profile(config):
        reader = Client(config, budget=budget)
        stack.callback(reader.close)
        return reader

    client = open_profile(p)
    direct = read_only and (
        cmd in {"display", "view", "list", "search", "categories", "conflicts", "get"}
        or (cmd == "free" and not args.people)
        or (cmd == "busy" and args.name is None)
    )
    cals = client.discover(pinned=direct)
    if cmd == "calendars":
        return dict(
            calendars=[
                c["name"]
                for c in cals
                if not args.name or args.name.casefold() in c["name"].casefold()
            ],
            aliases=list(p["aliases"]),
        ), zone
    path = client.own(cals)
    if cmd in ("snapshot", "changes"):
        from .snapshots import execute

        return execute(args, client, path, zone), zone
    if cmd == "people":
        from .availability import people

        return people(client, cals, path, p["aliases"], args.action, args.name), zone
    if cmd == "availability":
        from .availability import matrix

        return matrix(
            client, cals, path, p["aliases"], args, a, b, zone, before, after, blocks
        ), zone
    if cmd in ("update", "move", "delete"):
        return change(client, path, cmd, obj, args.confirm, zone), zone
    if cmd == "display":
        from .display import collect

        require(b - a <= timedelta(days=101), "Сократите период.")
        rows = {display_role: client.read(path, a, b, zone)}
        if args.compare:
            alt_name, alt = configured("actuals")
            reader = open_profile(alt)
            other = reader.own(reader.discover(pinned=True))
            require(
                (reader.base.hostname, reader.base.port or 443, other)
                != (client.base.hostname, client.base.port or 443, path),
                "Один календарь настроен для двух ролей.",
                3,
            )
            rows["actuals"] = reader.read(other, a, b, ZoneInfo(alt["timezone"]))
        result = collect(a, b, zone, rows)
        result["today"] = datetime.now(zone).date().isoformat()
        return result, zone
    if cmd == "meeting":
        if args.action == "capabilities":
            return meetings.capabilities(client, path)[0], zone
        if args.action == "status":
            return meetings.status(client, path, args.uid), zone
        if args.action == "pending":
            return meetings.pending(client, path, a, b, zone), zone
        if args.action in ("respond", "participants"):
            from .participation import change as participate
            return participate(client, path, args.profile, args.action, payload(),
                               args.confirm_notifications), zone
        if args.action == "propose":
            from .proposals import propose

            return propose(client, path, args.profile, payload(), args.confirm_notifications), zone
        from .invitations import write

        return write(
            client,
            path,
            args.profile,
            zone,
            args.action,
            payload(),
            args.confirm_notifications,
        ), zone
    if cmd == "check":
        return dict(connected=True, visible=len(cals), timezone=p["timezone"]), zone
    if cmd == "get":
        if args.uid is not None:
            match = client.lookup(path, args.uid)
            if not match:
                return dict(found=False, event=None), zone
            _, cal, etag = match
            components = cal.walk("VEVENT")
            masters = [e for e in components if "RECURRENCE-ID" not in e]
            require(len(masters) == 1, "Нет однозначной основной записи серии.", 4)
            master = masters[0]
            return dict(
                found=True,
                event=item(master, zone),
                etag=etag,
                recurring=len(components) > 1
                or any(k in master for k in ("RRULE", "RDATE", "RECURRENCE-ID")),
            ), zone
        event = readback(
            client, resource(path, "ac-" + args.key + "@agent-calendar"), zone
        )
        return dict(found=bool(event), event=event), zone
    if cmd == "add":
        return create(client, path, data, event, zone), zone
    paths = [] if cmd == "busy" and emails else [path]
    if cmd == "busy" and args.name is not None:
        paths = [resolve(cals, args.name, p["aliases"])]
        require(
            path not in paths,
            "Это календарь владельца. Для своей занятости опустите --name.",
            3,
        )
    if cmd in ("free", "book"):
        paths = [resolve(cals, x, p["aliases"]) for x in args.people] + [path]
        require(
            len(set(paths)) == len(paths),
            "Уточните коллег. Выбран повторяющийся или собственный календарь.",
            3,
        )
        people = [
            next(c["name"] for c in cals if c["path"] == target)
            for target in paths[:-1]
        ]
    events = []
    left, right = (a - after, b + before) if cmd in ("free", "book") else (a, b)
    sources = {
        (client.base.hostname, client.base.port or 443, target) for target in paths
    }
    for name, other in extras.items():
        reader = open_profile(other)
        source = reader.own(reader.discover(pinned=read_only))
        identity = (reader.base.hostname, reader.base.port or 443, source)
        require(
            identity not in sources,
            "Повторяющийся календарь. Проверьте набор профилей.",
            3,
        )
        sources.add(identity)
        rows = reader.read(source, left, right, ZoneInfo(other["timezone"]))
        reader.close()
        events.extend(dict(e, profile=name) for e in rows)
    for target in dict.fromkeys(paths):
        if cmd == "search":
            rows = client.read(target, a, b, zone, participant=args.participant)
            for e in rows:
                if args.text and not any(
                    args.text.casefold() in e[k].casefold()
                    for k in ("summary", "description", "location")
                ):
                    continue
                if all(
                    value is None or value.casefold() == e[k].casefold()
                    for k, value in (
                        ("project", args.project),
                        ("category", args.category),
                    )
                ):
                    events.append(e)
        else:
            rows = client.read(target, left, right, zone)
            if cmd == "free" and target == path and args.ignore_uid is not None:
                from .availability import ignore_one

                rows = ignore_one(client, path, args.ignore_uid, rows)
            if cmd == "conflicts":
                rows = [dict(e, profile=args.profile) for e in rows]
            events.extend(rows)
    if emails:
        from .freebusy import collect as query_busy

        for periods in query_busy(client, emails, left, right):
            events.extend(periods)
    result = dict(start=a, end=b, timezone=p["timezone"])
    if cmd == "view" and not args.json:
        return agenda(events, a, b, zone), zone
    if cmd in ("view", "list", "search"):
        result["items"] = events
    elif cmd == "conflicts":
        result["conflicts"] = conflicts(events, a, b)
    elif cmd == "categories":
        result["items"] = categories(events, a, b)
    elif cmd == "busy":
        result["busy"] = intervals(occupied(events, a, b))
    else:
        if cmd == "book":
            a = max(
                a,
                datetime.now(UTC).replace(second=0, microsecond=0)
                + timedelta(minutes=1),
            )
        events = [*padded(events, before, after), *blocks]
        slots = list(
            windows(events, a, b, zone, args.hours, args.minutes, args.weekdays)
        )
        if cmd == "free":
            result["free"] = intervals(slots)
        else:
            require(slots, "Нет подходящего свободного окна.", 4)
            start = at or slots[0][0]
            require(
                any(x <= start and start + duration <= y for x, y in slots),
                "Окно недоступно. Запросите новый предпросмотр.",
                4,
            )
            data, event = draft(obj, zone, (start, start + duration))
            if args.confirm:
                return create(client, path, data, event, zone), zone
            return dict(
                preview=True, event=event, calendars=people, profiles=requested,
                **({"email_count": len(emails)} if emails else {}),
            ), zone
    return result, zone


def main():
    logging.disable()
    warnings.filterwarnings("ignore")
    import getpass

    warnings.filterwarnings("error", category=getpass.GetPassWarning)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    details = {}
    try:
        p = parser()
        if not sys.argv[1:]:
            p.print_help()
            return 0
        flags = [
            s.split("=", 1)[0]
            for s in sys.argv[1:]
            if s.startswith("--")
            and s.split("=", 1)[0] not in ("--with", "--with-email", "--also", "--exclude")
        ]
        require(len(flags) == len(set(flags)), "Параметр задан дважды.")
        args = p.parse_args()
        result, zone = run(args)
        if isinstance(result, str):
            print(
                "".join(ch if ch.isprintable() or ch == "\n" else " " for ch in result)
            )
        else:
            print(
                json.dumps(
                    result,
                    ensure_ascii=False,
                    default=lambda t: (t.astimezone(zone) if isinstance(t, datetime) else t).isoformat(),
                )
            )
        return 0
    except Problem as exc:
        message, code = str(exc), exc.code
        details = exc.details
    except KeyboardInterrupt:
        message, code = "Операция прервана. Перед повтором записи проверьте get.", 130
    except (ValueError, ZoneInfoNotFoundError, OverflowError):
        message, code = (
            "Проверьте даты, часовой пояс, JSON и формат данных календаря.",
            2,
        )
    except Exception:
        message, code = (
            "Ошибка подключения или неполные данные. Проверьте check, доступ и период.",
            4,
        )
    print(
        json.dumps(
            dict(
                error=message,
                code=code,
                kind={
                    2: "input",
                    3: "access",
                    4: "unavailable",
                    5: "unverified",
                    130: "interrupted",
                }[code],
                **details,
            ),
            ensure_ascii=False,
        ),
        file=sys.stderr,
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
