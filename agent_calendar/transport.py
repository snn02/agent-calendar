"""One profile per session. A read command shares only its retry budget."""
import errno
import http.client
import socket
import ssl
import time

from . import Problem


LIMIT = 16 * 1024 * 1024
READ_METHODS = frozenset({"GET", "PROPFIND", "REPORT", "OPTIONS"})
TRANSIENT = {errno.ETIMEDOUT, errno.ECONNRESET, errno.ECONNABORTED, errno.EPIPE}
MESSAGES = {
    "dns": "Не удалось определить адрес сервера.",
    "tcp": "Не удалось установить TCP-соединение.",
    "tls": "Не удалось установить защищённое соединение TLS.",
    "http": "Ошибка обмена HTTP с сервером CalDAV.",
    "parse": "Не удалось разобрать ответ календаря.",
}


class Failure(Problem):
    """Only locally defined messages and fields can enter CLI diagnostics."""

    def __init__(self, stage, reason, attempts, *, status=None, transient=False):
        denied = status in (401, 403)
        if denied:
            message = "Сервер отклонил доступ. Проверьте учётную запись и права."
        elif status is not None:
            message = f"Ошибка CalDAV (HTTP {status})."
        else:
            message = MESSAGES[stage]
        super().__init__(message, 3 if denied else 4)
        self.details = dict(stage=stage, reason=reason, attempts=attempts)
        if status is not None:
            self.details["http_status"] = status
        self.transient = transient


class ReadBudget:
    def __init__(self):
        self.delays = iter((0.25, 1.0))

    def pause(self):
        delay = next(self.delays, None)
        if delay is None:
            return False
        time.sleep(delay)
        return True


class _TLSContext(ssl.SSLContext):
    """Distinguish a handshake timeout from TCP connect without replacing HTTPS."""

    def wrap_socket(self, *args, **kwargs):
        try:
            return super().wrap_socket(*args, **kwargs)
        except TimeoutError:
            raise ssl.SSLError("handshake timeout") from None
        except ssl.SSLError:
            raise
        except OSError:
            raise ssl.SSLError("handshake failed") from None


class Transport:
    def __init__(self, base, budget=None):
        self.base = base
        self.budget = budget
        self.connection = None
        self.attempts = 0
        self.context = _TLSContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.context.load_default_certs()

    def close(self):
        conn, self.connection = self.connection, None
        if conn is not None:
            conn.close()

    def request(self, method, path, body, headers):
        safe = self.budget is not None and method in READ_METHODS
        if not safe:
            self.close()
        self.attempts = 0
        while True:
            self.attempts += 1
            try:
                return self._exchange(method, path, body, headers, safe)
            except Failure as error:
                if not safe or not error.transient or not self.budget.pause():
                    raise

    def _exchange(self, method, path, body, headers, safe):
        phase = "tcp"
        keep = False
        res = None
        try:
            if self.connection is None:
                self.connection = http.client.HTTPSConnection(
                    self.base.hostname, self.base.port, timeout=20, context=self.context
                )
                self.connection.connect()
            conn = self.connection
            phase = "http"
            conn.request(method, path, body, headers)
            res = conn.getresponse()
            status = res.status
            # GET 404 and conditional write 412 participate in readback/conflict logic.
            expected = (method == "GET" and status == 404) or (
                method in {"PUT", "DELETE"} and status == 412
            )
            if not (200 <= status < 300 or expected):
                raise Failure(
                    "http", "status", self.attempts, status=status,
                    transient=status in (502, 503, 504) and res.getheader("Retry-After") is None,
                )
            data = res.read(LIMIT + 1)
            if len(data) > LIMIT:
                raise Failure("http", "size_limit", self.attempts)
            # read(amt) can return early on EOF without raising IncompleteRead.
            if res.length:
                raise Failure("http", "incomplete", self.attempts, transient=True)
            result = res.getheader("DAV", "") if method == "OPTIONS" else res.getheader("ETag")
            keep = safe and not res.will_close and conn.sock is not None
            return status, data, result
        except socket.gaierror as exc:
            raise Failure(
                "dns", "resolution", self.attempts, transient=exc.errno == socket.EAI_AGAIN
            ) from None
        except ssl.SSLCertVerificationError:
            raise Failure("tls", "certificate", self.attempts) from None
        except ssl.SSLError:
            raise Failure("tls", "protocol", self.attempts) from None
        except TimeoutError:
            raise Failure(phase, "timeout", self.attempts, transient=True) from None
        except (http.client.IncompleteRead, http.client.RemoteDisconnected):
            raise Failure("http", "incomplete", self.attempts, transient=True) from None
        except http.client.HTTPException:
            raise Failure("http", "protocol", self.attempts) from None
        except OSError as exc:
            raise Failure(
                phase, "connection", self.attempts,
                transient=isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError))
                or exc.errno in TRANSIENT,
            ) from None
        finally:
            try:
                if res is not None:
                    res.close()
            finally:
                if not keep:
                    self.close()
