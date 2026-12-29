import base64
import re
from xml.etree.ElementTree import ParseError
from defusedxml.common import DefusedXmlException
from urllib.parse import urlsplit, urljoin, quote, unquote
from defusedxml.ElementTree import fromstring
from . import Problem, require
from .profiles import credentials, allow_write
from .transport import Failure, READ_METHODS, Transport

D = "{DAV:}"
C = "{urn:ietf:params:xml:ns:caldav}"
NS = 'xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"'
CALENDAR_FIELDS = "<d:displayname/><d:resourcetype/><c:supported-calendar-component-set/>"


def parts(url):
    require(
        url and all(x.isprintable() for x in url) and not any(x in url for x in "\\?#"),
        "Недопустимый адрес CalDAV.",
        3,
    )
    p = urlsplit(url)
    require(
        p.scheme == "https"
        and p.hostname
        and p.username is None
        and not any(x.isspace() for x in p.netloc),
        "Нужен адрес HTTPS без логина и параметров.",
        3,
    )
    return p


def multi(data):
    doc = fromstring(data, forbid_dtd=True)
    require(doc.tag == D + "multistatus", "Неверный ответ CalDAV.", 4)
    for row in doc:
        require(
            row.tag == D + "response" and row.find(D + "status") is None,
            "Неполный ответ CalDAV.",
            4,
        )
        hrefs = row.findall(D + "href")
        require(len(hrefs) == 1 and hrefs[0].text, "Неоднозначный адрес ресурса.", 4)
        props = {}
        for ps in row.findall(D + "propstat"):
            statuses = ps.findall(D + "status")
            groups = ps.findall(D + "prop")
            require(len(statuses) == len(groups) == 1, "Неоднозначные свойства DAV.", 4)
            if (statuses[0].text or "").split()[1] == "200":
                for el in groups[0]:
                    require(el.tag not in props, "Повтор свойства DAV.", 4)
                    props[el.tag] = el
        yield hrefs[0].text, props


def resolve(cals, query, aliases):
    key = query.strip().casefold()
    require(key, "Укажите имя.")
    if key in aliases:
        matches = [c for c in cals if c["path"] == aliases[key]]
    else:
        matches = [c for c in cals if key == c["name"].casefold()]
        if not matches:
            pattern = re.compile(r"(?<!\w)" + re.escape(key) + r"(?!\w)")
            matches = [c for c in cals if pattern.search(c["name"].casefold())]
    if len(matches) > 1:
        raise Problem("Несколько совпадений. Уточните имя через calendars --name.", 3)
    require(matches, "Нет доступного календаря с таким именем. Проверьте calendars.", 3)
    return matches[0]["path"]


class Client:
    def __init__(self, p, login=None, *, budget=None):
        self.p = p
        self.base = parts(p["url"])
        self.start = self.path(p["url"])
        self.user, self.password = login or credentials(p)
        require(
            self.user and ":" not in self.user and self.password,
            "Проверьте логин и пароль.",
            3,
        )
        self.transport = Transport(self.base, budget)

    def close(self):
        self.transport.close()

    def path(self, href):
        require(href and not href.startswith("//"), "Нет безопасной ссылки CalDAV.", 4)
        u = parts(urljoin(self.p["url"], href))
        require(
            (u.hostname, u.port or 443) == (self.base.hostname, self.base.port or 443),
            "Смена сервера запрещена.",
            4,
        )
        require(
            not any(s in (".", "..") for s in unquote(u.path).split("/"))
            and "\\" not in unquote(u.path)
        )
        return quote(u.path or "/", safe="/%:@-._~!$&'()*+,;=")

    def request(self, method, path, body=b"", **headers):
        require(
            path.startswith("/")
            and not path.startswith("//")
            and self.path(path) == path
        )
        if method not in READ_METHODS:
            allow_write(self.p)
        auth = base64.b64encode((self.user + ":" + self.password).encode()).decode()
        headers["Authorization"] = "Basic " + auth
        if body:
            headers["Content-Type"] = (
                "text/calendar" if method in ("PUT", "POST") else "application/xml"
            ) + "; charset=utf-8"
        return self.transport.request(method, path, body, headers)

    def query(self, method, path, xml, depth=1):
        status, data, _ = self.request(method, path, xml.encode(), Depth=str(depth))
        if status != 207:
            raise Failure("http", "status", self.transport.attempts, status=status)
        try:
            return list(multi(data))
        except (ParseError, DefusedXmlException, Problem, IndexError, AttributeError,
                TypeError, ValueError, LookupError):
            raise Failure("parse", "xml", self.transport.attempts) from None

    def prop(self, path, fields, depth=0):
        return self.query(
            "PROPFIND",
            path,
            f"<d:propfind {NS}><d:prop>{fields}</d:prop></d:propfind>",
            depth,
        )

    def discover(self, *, pinned=False):
        if pinned and "path" in self.p:
            return [self._selected()]
        rows = self.prop(
            self.start, "<d:current-user-principal/><c:calendar-home-set/>"
        )
        require(len(rows) == 1, "Нет корня CalDAV.", 4)
        props = rows[0][1]
        if C + "calendar-home-set" not in props:
            principal = self.path(
                props[D + "current-user-principal"].findtext(D + "href")
            )
            props = self.prop(principal, "<c:calendar-home-set/>")[0][1]
        cals = {}
        for home in props[C + "calendar-home-set"].findall(D + "href"):
            rows = self.prop(
                self.path(home.text),
                CALENDAR_FIELDS,
                1,
            )
            for href, pr in rows:
                if (
                    D + "resourcetype" not in pr
                    or pr[D + "resourcetype"].find(C + "calendar") is None
                ):
                    continue
                comps = pr.get(C + "supported-calendar-component-set")
                if comps is not None and not any(
                    x.get("name") == "VEVENT" for x in comps
                ):
                    continue
                path = self.path(href).rstrip("/") + "/"
                name = pr[D + "displayname"].text if D + "displayname" in pr else None
                if name and name.strip():
                    cals[path] = {"path": path, "name": name.strip()}
        require(cals, "Нет доступных календарей событий.", 3)
        return list(cals.values())

    def _selected(self):
        """Depth 0 validates a pinned collection without enumerating other calendars."""
        path = self.p["path"]
        require(
            isinstance(path, str) and path.startswith("/") and path.endswith("/")
            and self.path(path) == path,
            "Проверьте путь календаря в профиле.", 3,
        )
        rows = self.prop(path, CALENDAR_FIELDS)
        require(len(rows) == 1, "Неоднозначный ответ о календаре.", 4)
        href, props = rows[0]
        kind = props.get(D + "resourcetype")
        name = props.get(D + "displayname")
        comps = props.get(C + "supported-calendar-component-set")
        require(
            href and self.path(href).rstrip("/") + "/" == path
            and kind is not None and kind.find(C + "calendar") is not None
            and name is not None and (name.text or "").strip() == self.p["calendar_name"]
            and (comps is None or any(x.get("name") == "VEVENT" for x in comps)),
            "Не удалось подтвердить выбранный календарь. Проверьте check и профиль.", 3,
        )
        return {"name": name.text.strip(), "path": path}

    def own(self, cals):
        matches = [
            c
            for c in cals
            if c["name"] == self.p["calendar_name"]
            and c["path"] == self.p.get("path", c["path"])
        ]
        require(
            len(matches) == 1, "Календарь профиля недоступен или имя неоднозначно.", 3
        )
        return matches[0]["path"]

    def read(self, path, start, end, zone, participant=None, *, pending_for=None):
        from .events import decoding_calendar, expand
        from datetime import timedelta

        # Floating and all-day dates may be filtered in the server's own zone.
        a, b = [
            t.strftime("%Y%m%dT%H%M%SZ")
            for t in (start - timedelta(days=1), end + timedelta(days=1))
        ]
        xml = f"""<c:calendar-query {NS}><d:prop><c:calendar-data/></d:prop>
        <c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">
        <c:time-range start="{a}" end="{b}"/></c:comp-filter></c:comp-filter></c:filter>
        </c:calendar-query>"""
        events = []
        for _, pr in self.query("REPORT", path, xml):
            require(
                C + "calendar-data" in pr and pr[C + "calendar-data"].text,
                "Часть событий недоступна.",
                4,
            )
            with decoding_calendar(self):
                events.extend(
                    expand(pr[C + "calendar-data"].text, start, end, zone, participant, pending_for)
                )
            require(len(events) <= 20000, "Сократите период.", 4)
        return sorted(events, key=lambda e: e["start"])

    def lookup(self, path, uid, *, validate_source=None):
        """Use a server-side filter then compare UID exactly, never use UID as a path."""
        from xml.sax.saxutils import escape
        from .events import decoding_calendar, parse

        require(uid and len(uid) <= 1024 and uid.isprintable(), "Проверьте UID.")
        xml = f"""<c:calendar-query {NS}><d:prop><c:calendar-data/></d:prop>
        <c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">
        <c:prop-filter name="UID"><c:text-match>{escape(uid)}</c:text-match></c:prop-filter>
        </c:comp-filter></c:comp-filter></c:filter></c:calendar-query>"""
        matches = []
        for href, pr in self.query("REPORT", path, xml):
            require(
                C + "calendar-data" in pr and pr[C + "calendar-data"].text,
                "Неполный ответ поиска.",
                4,
            )
            with decoding_calendar(self):
                events = parse(pr[C + "calendar-data"].text).walk("VEVENT")
            if not any(str(e.get("UID", "")) == uid for e in events):
                continue
            require(
                href
                and not href.startswith("//")
                and not any(x in href for x in ("?", "#", "\\", "\r", "\n")),
                "Недопустимый адрес ресурса.",
                4,
            )
            url = self.path(urljoin(urljoin(self.p["url"], path), href))
            leaf = url.removeprefix(path)
            require(
                url.startswith(path)
                and leaf
                and "/" not in leaf
                and not re.search(r"%25|%2f|%5c|%00", leaf, re.I),
                "Ресурс вне выбранного календаря.",
                4,
            )
            matches.append(url)
        if not matches:
            return None
        require(len(matches) == 1, "UID неоднозначен.", 4)
        url = matches[0]
        status, data, etag = self.request("GET", url)
        require(status == 200, "Событие недоступно. Повторите поиск.", 4)
        if validate_source is not None:
            validate_source(data)
        with decoding_calendar(self):
            cal = parse(data)
        require(
            all(str(e.get("UID", "")) == uid for e in cal.walk("VEVENT")),
            "Несовпадение UID.",
            4,
        )
        return url, cal, etag
