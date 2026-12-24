import base64
import re
import http.client
import ssl
from urllib.parse import urlsplit, urljoin, quote, unquote
from defusedxml.ElementTree import fromstring
from . import Problem, require
from .profiles import credentials, allow_write

D = "{DAV:}"
C = "{urn:ietf:params:xml:ns:caldav}"
NS = 'xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"'
LIMIT = 16 * 1024 * 1024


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
        props = {}
        for ps in row.findall(D + "propstat"):
            if ps.findtext(D + "status", "").split()[1] == "200":
                props.update({el.tag: el for el in ps.find(D + "prop")})
        yield row.findtext(D + "href"), props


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
    def __init__(self, p, login=None):
        self.p = p
        self.base = parts(p["url"])
        self.start = self.path(p["url"])
        self.user, self.password = login or credentials(p)
        require(
            self.user and ":" not in self.user and self.password,
            "Проверьте логин и пароль.",
            3,
        )
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.ctx.load_default_certs()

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
        if method not in ("GET", "REPORT", "PROPFIND", "OPTIONS"):
            allow_write(self.p)
        auth = base64.b64encode((self.user + ":" + self.password).encode()).decode()
        headers["Authorization"] = "Basic " + auth
        if body:
            headers["Content-Type"] = (
                "text/calendar" if method in ("PUT", "POST") else "application/xml"
            ) + "; charset=utf-8"
        conn = http.client.HTTPSConnection(
            self.base.hostname, self.base.port, timeout=20, context=self.ctx
        )
        try:
            conn.request(method, path, body, headers)
            res = conn.getresponse()
            data = res.read(LIMIT + 1)
            require(len(data) <= LIMIT, "Слишком большой ответ. Сократите период.", 4)
            if res.status in (401, 403):
                raise Problem(
                    "Сервер отклонил доступ. Проверьте учётную запись и права.", 3
                )
            if method == "OPTIONS":
                return res.status, data, res.getheader("DAV", "")
            return res.status, data, res.getheader("ETag")
        finally:
            conn.close()

    def query(self, method, path, xml, depth=1):
        status, data, _ = self.request(method, path, xml.encode(), Depth=str(depth))
        require(
            status == 207, f"Ошибка CalDAV (HTTP {status}). Проверьте URL и права.", 4
        )
        return list(multi(data))

    def prop(self, path, fields, depth=0):
        return self.query(
            "PROPFIND",
            path,
            f"<d:propfind {NS}><d:prop>{fields}</d:prop></d:propfind>",
            depth,
        )

    def discover(self):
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
                "<d:displayname/><d:resourcetype/><c:supported-calendar-component-set/>",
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

    def read(self, path, start, end, zone, participant=None):
        from .events import expand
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
            events.extend(
                expand(pr[C + "calendar-data"].text, start, end, zone, participant)
            )
            require(len(events) <= 20000, "Сократите период.", 4)
        return sorted(events, key=lambda e: e["start"])

    def lookup(self, path, uid, *, validate_source=None):
        """Use a server-side filter then compare UID exactly, never use UID as a path."""
        from xml.sax.saxutils import escape
        from .events import parse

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
        cal = parse(data)
        require(
            all(str(e.get("UID", "")) == uid for e in cal.walk("VEVENT")),
            "Несовпадение UID.",
            4,
        )
        return url, cal, etag
