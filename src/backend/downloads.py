"""Stream voiceover archives and report the current download to Decky."""
import errno
import math
import shutil
import socket
import ssl
import time
from collections import deque
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from threading import Condition
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from src.backend.archive_contract import validate_https_url

CHUNK = 128 * 1024
TIMEOUT = 10
ATTEMPTS = 3
HTTP_RETRY = {408, 425, 429, 500, 502, 503, 504}
PAUSABLE = {"connecting", "downloading", "retrying"}
TERMINAL = {"done", "cancelled", "failed"}


class Cancelled(Exception):
    pass


class Paused(Exception):
    pass


class DownloadError(ValueError):
    def __init__(self, message, *, retry=False, delay=None, restart=False):
        super().__init__(message)
        self.retry = retry
        self.delay = delay
        self.restart = restart


class DownloadJob:
    def __init__(self, appid, target, log, cooldowns=None):
        self.log = log
        self.condition = Condition()
        self.paused = False
        self.cancelled = False
        self.cooldowns = cooldowns if cooldowns is not None else {}
        self.events = deque(maxlen=16)
        self.state = {
            "id": uuid4().hex, "appid": appid, "target": target, "phase": "starting",
            "received": 0, "total": 0, "speed": 0, "retryAt": None, "message": "",
        }

    def status(self):
        with self.condition:
            retry = self.state["retryAt"]
            seconds = max(0, math.ceil(retry - time.time())) if retry is not None else 0
            return {**self.state, "retrySeconds": seconds, "events": list(self.events)}

    def event(self, message):
        with self.condition:
            self.events.append({"time": time.time(), "message": message})
        self.log.info("Voiceover app=%s task=%s %s", self.state["appid"], self.state["id"], message)

    def update(self, **values):
        with self.condition:
            self.state.update(values)

    def command(self, action):
        with self.condition:
            phase = self.state["phase"]
            if action == "pause" and phase in PAUSABLE:
                self.paused = True
                self.state.update(phase="pausing", speed=0)
            elif action == "resume" and phase in {"paused", "pausing"}:
                self.paused = False
                self.state.update(phase="connecting")
                self.event("Загрузка продолжена")
            elif action == "cancel" and phase in PAUSABLE | {"starting", "paused", "pausing", "verifying"}:
                self.cancelled = True
                self.state.update(phase="cancelling", speed=0, retryAt=None)
            else:
                raise ValueError("Команда недоступна на текущем этапе.")
            self.condition.notify_all()

    def check(self, **new_state):
        with self.condition:
            if self.cancelled:
                raise Cancelled()
            if self.paused:
                raise Paused()
            self.state.update(new_state)

    def wait(self, seconds=0):
        deadline = time.monotonic() + seconds
        retry_at = time.time() + seconds if seconds else None
        with self.condition:
            while not self.cancelled:
                if self.paused:
                    if self.state["phase"] != "paused":
                        self.state.update(phase="paused", speed=0, retryAt=retry_at)
                        self.event("Загрузка на паузе. Полученные данные сохранены.")
                    self.condition.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.state.update(phase="connecting", speed=0, retryAt=None)
                    return
                self.state.update(phase="retrying", speed=0, retryAt=retry_at)
                self.condition.wait(remaining)
        raise Cancelled()


def https(url):
    try:
        return validate_https_url(url)
    except ValueError as error:
        raise DownloadError(str(error)) from None


class HTTPSRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, https(newurl))


def retry_after(value, *, numeric_limit=86_401):
    if not value:
        return None
    if value.isascii() and value.isdecimal():
        delay = int(value[:10])
        return float(delay if numeric_limit is None else min(delay, numeric_limit))
    try:
        return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def http_error(error):
    code = error.code
    if code in {404, 410}:
        reason = "файл удалён или ссылка устарела"
    elif code in {401, 403}:
        reason = "сервер отказал в доступе"
    elif code == 429:
        reason = "сервер ограничил частоту запросов"
    elif code >= 500:
        reason = "ошибка сервера"
    else:
        reason = "сервер отклонил запрос"
    delay = retry_after(error.headers.get("Retry-After")) if error.headers else None
    error.close()
    return DownloadError(f"HTTP {code} · {reason}", retry=code in HTTP_RETRY, delay=delay, restart=code == 416)


def connection_error(error):
    reason = error.reason if isinstance(error, URLError) else error
    if isinstance(reason, ssl.SSLError):
        return DownloadError("Не удалось проверить защищённое соединение с сервером.")
    if isinstance(reason, TimeoutError):
        return DownloadError("Сервер слишком долго не отвечал.", retry=True)
    if isinstance(reason, socket.gaierror):
        return DownloadError("Не удалось найти сервер. Проверьте подключение и DNS.", retry=True)
    return DownloadError("Сетевое соединение прервалось или сервер недоступен.", retry=True)


def open_archive(opener, url, offset):
    headers = {"User-Agent": "DeckyVoiceovers/0.1", "Accept-Encoding": "identity"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    try:
        return opener.open(Request(https(url), headers=headers), timeout=TIMEOUT)
    except HTTPError as error:
        raise http_error(error) from None
    except (OSError, HTTPException) as error:
        raise connection_error(error) from None


def body_offset(response, offset, size):
    mime = response.headers.get_content_type()
    if response.headers.get("Content-Type") and (
        mime.startswith("text/") or mime in {"application/json", "application/xml", "application/xhtml+xml"}
    ):
        raise DownloadError("Сервер вернул страницу или сообщение вместо ZIP.")
    if response.status == 200:
        offset = 0
    elif response.status != 206:
        raise DownloadError(f"HTTP {response.status} · неожиданный ответ вместо ZIP.")
    elif response.headers.get("Content-Range") != f"bytes {offset}-{size - 1}/{size}":
        raise DownloadError("Сервер прислал неверный диапазон данных.", restart=True)
    length = response.headers.get("Content-Length")
    if length is not None and (not length.isdecimal() or int(length) != size - offset):
        raise DownloadError("Размер ответа сервера не совпал с каталогом.")
    return offset


def stream_archive(opener, url, destination, size, job):
    offset = destination.stat().st_size if destination.is_file() else 0
    with open_archive(opener, url, offset) as response:
        received = body_offset(response, offset, size)
        job.event(f"HTTP {response.status} · сервер отправляет ZIP")
        if offset and not received:
            job.event("Сервер не поддержал докачку. ZIP загружается заново.")
        elif offset:
            job.event(f"Докачка с {offset} байт.")
        if shutil.disk_usage(destination.parent).free + offset - received < size - received:
            raise OSError(errno.ENOSPC, "Недостаточно места для ZIP.")
        job.check(phase="downloading", received=received, speed=0, message="")
        last_time, last_size = time.monotonic(), received
        with destination.open("ab" if received else "wb") as output:
            while received < size:
                job.check()
                try:
                    chunk = response.read1(min(CHUNK, size - received))
                except (OSError, HTTPException) as error:
                    raise connection_error(error) from None
                if not chunk:
                    raise DownloadError("Сервер оборвал загрузку ZIP.", retry=True)
                output.write(chunk)
                received += len(chunk)
                now = time.monotonic()
                if now - last_time >= 0.5:
                    job.update(received=received, speed=round((received - last_size) / (now - last_time)))
                    last_time, last_size = now, received
            try:
                if response.read1(1):
                    output.close()
                    destination.unlink()
                    raise DownloadError("Сервер прислал больше данных, чем указано в каталоге.")
            except (OSError, HTTPException) as error:
                raise connection_error(error) from None
    job.check(phase="verifying", received=received, speed=0)
    return offset > 0 and received > 0 and response.status == 206


def fetch_archive(urls, destination, size, expected, digest, job):
    opener = build_opener(HTTPSRedirect)
    last_error = "В каталоге нет прямых ссылок на ZIP."
    for url in urls:
        host = urlsplit(url).hostname or "неизвестный сервер"
        attempt = 1
        cooldown = job.cooldowns.pop(host, 0)
        if cooldown > time.monotonic():
            job.cooldowns[host] = cooldown
            job.event(f"{host} · ждём разрешённого сервером повтора")
            job.wait(cooldown - time.monotonic())
        while attempt <= ATTEMPTS:
            job.wait()
            job.event(f"{host} · попытка {attempt}/{ATTEMPTS}")
            try:
                if destination.is_file() and destination.stat().st_size == size:
                    job.check(phase="verifying", received=size)
                    if digest(destination) == expected:
                        job.event("Ранее загруженный ZIP проверен. SHA-256 совпал.")
                        return
                    destination.unlink()
                resumed = stream_archive(opener, url, destination, size, job)
                if digest(destination) == expected:
                    job.event(f"{host} · SHA-256 совпал")
                    return
                destination.unlink()
                raise DownloadError("SHA-256 не совпал с каталогом.", retry=resumed)
            except Paused:
                job.update(received=destination.stat().st_size if destination.is_file() else 0)
                continue
            except DownloadError as error:
                last_error = f"{host} · {error}"
                job.event(last_error)
                received = destination.stat().st_size if destination.is_file() else 0
                job.update(message=last_error, received=received, speed=0)
                if error.restart and received and attempt < ATTEMPTS:
                    destination.unlink()
                    job.update(received=0)
                    job.event("Сервер отклонил докачку. Повтор с начала.")
                    attempt += 1
                    continue
                if error.delay is not None:
                    job.cooldowns[host] = time.monotonic() + min(error.delay, 86_401)
                if not error.retry or attempt == ATTEMPTS:
                    break
                delay = error.delay if error.delay is not None else 2 ** (attempt - 1)
                if delay > 86_400:
                    job.event(f"{host} · ожидание дольше суток, переход к следующему зеркалу")
                    break
                job.event(f"{host} · повтор через {delay:.0f} с")
                job.wait(delay)
                attempt += 1
    raise DownloadError(last_error)
