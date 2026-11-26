"""Load the published library and preserve a usable snapshot when offline."""
import gzip
import json
import logging
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from http.client import HTTPException
from io import BytesIO
from pathlib import Path
from random import uniform
from threading import Lock
from time import monotonic, time
from urllib.error import HTTPError
from urllib.request import Request, build_opener
from zlib import error as CompressionError

from src.backend.archive_contract import (
    append_sizes_spec,
    archive_spec,
    numbered_patch_spec,
    write_state,
)
from src.backend.downloads import HTTPSRedirect, https, retry_after

CATALOG_LIMIT = 4 * 1024 * 1024
CATALOG_ERRORS = (OSError, HTTPException, EOFError, CompressionError, ValueError, TypeError, AttributeError, KeyError)
CONDITIONAL_HEADERS = {"ETag": "If-None-Match", "Last-Modified": "If-Modified-Since"}
SOURCE_LOCK = Lock()


@dataclass(frozen=True)
class CatalogRefresh:
    interval: int = 1800
    jitter: int = 600
    startup_jitter: int = 300
    retry_base: int = 60
    retry_max: int = 3600

    @classmethod
    def from_config(cls, config):
        settings = config.get("catalogRefresh", {})
        if not isinstance(settings, dict):
            raise ValueError("catalogRefresh должен быть объектом")
        defaults = cls()
        fields = {
            "interval": ("intervalSeconds", 1), "jitter": ("jitterSeconds", 0),
            "startup_jitter": ("startupJitterSeconds", 0), "retry_base": ("retryBaseSeconds", 1),
            "retry_max": ("retryMaxSeconds", 1),
        }
        values = {}
        for name, (key, minimum) in fields.items():
            value = settings.get(key, getattr(defaults, name))
            if type(value) is not int or not minimum <= value <= 86_400:
                raise ValueError(f"catalogRefresh.{key} должен быть целым числом от {minimum} до 86400")
            values[name] = value
        if values["retry_max"] < values["retry_base"]:
            raise ValueError("catalogRefresh.retryMaxSeconds меньше retryBaseSeconds")
        return cls(**values)


def parse_catalog(data):
    version = data.get("schemaVersion")
    if version == 1 and isinstance(data.get("games"), dict):
        return data["games"]
    if version != 2 or not isinstance(data.get("games"), list):
        raise ValueError("Неподдерживаемая версия каталога")

    games = {}
    for game in data["games"]:
        appid = game.get("appid")
        if not appid or game["state"] == "nonsteam":
            continue
        if appid in games:
            raise ValueError(f"Повтор Steam AppID в каталоге: {appid}")
        blocked = {note["vendor"] for note in game.get("notes", []) if note.get("recheckZip")}
        releases = []
        if game["state"] in {"working", "partial", "ready"}:
            releases = [
                release for release in game.get("releases", [])
                if release.get("available") and release["vendor"] not in blocked
            ]
        record = {"title": game["title"], "releases": releases, "catalogStatus": game["catalogStatus"]}
        for key in ("preferredVersion", "unavailableOptions"):
            if key in game:
                record[key] = game[key]
        if edition := game.get("edition"):
            record["editionNotice"] = {"label": edition["label"], "note": edition["note"]}
        games[appid] = record
    return games


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def cache_validators(headers):
    return {name: value for name in CONDITIONAL_HEADERS
            if isinstance(value := headers.get(name), str) and value and "\r" not in value and "\n" not in value}


def fetch_catalog(url, validators):
    headers = {
        "Accept": "application/json", "User-Agent": "DeckyVoiceovers/catalog",
        "Accept-Encoding": "gzip",
        **{CONDITIONAL_HEADERS[name]: value for name, value in validators.items()},
    }
    request = Request(https(url), headers=headers)
    try:
        with build_opener(HTTPSRedirect).open(request, timeout=4) as response:
            if response.status != 200:
                raise ValueError(f"Unexpected catalog HTTP status: {response.status}")
            payload = response.read(CATALOG_LIMIT + 1)
            encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
            headers = cache_validators(response.headers)
    except HTTPError as error:
        if error.code != 304:
            raise
        with error:
            return None, cache_validators(error.headers or {})
    if encoding == "gzip" and len(payload) <= CATALOG_LIMIT:
        with gzip.GzipFile(fileobj=BytesIO(payload)) as compressed:
            payload = compressed.read(CATALOG_LIMIT + 1)
    elif encoding not in {"identity", "gzip"}:
        raise ValueError("Unknown catalog content encoding")
    if len(payload) > CATALOG_LIMIT:
        raise ValueError("Каталог озвучек слишком большой")
    return json.loads(payload), headers


def parse_shared_catalog(data):
    if data.get("schemaVersion") != 2:
        raise ValueError("Сервер не вернул общий каталог")
    games = parse_catalog(data)
    for appid, game in games.items():
        if not isinstance(appid, str) or not appid.isascii() or not appid.isdecimal():
            raise ValueError("Invalid Steam AppID in shared catalog")
        status = game["catalogStatus"]
        if not isinstance(game["title"], str) or not all(isinstance(status[key], str) for key in ("state", "label", "note")):
            raise ValueError("Invalid game status in shared catalog")
        for release in game["releases"]:
            archive_spec(release)
            if "numberedPatches" in release:
                numbered_patch_spec(release["numberedPatches"])
            if "appendSizes" in release:
                append_sizes_spec(release["appendSizes"])
            if not all(isinstance(release[key], str) and release[key] for key in ("vendor", "version", "file")):
                raise ValueError("Invalid release in shared catalog")
            for key in ("builds", "urls", "requiredPaths", "optionalPaths"):
                values = release.get(key, [])
                if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
                    raise ValueError(f"Invalid {key} in shared catalog")
    return games


class RemoteCatalog:
    def __init__(self, url, path, policy, *, legacy=None):
        self.url = url
        self.path = path
        self.policy = policy
        self.legacy = legacy
        self.lock = Lock()
        self.next_check = None
        self.stored = {}
        self.persisted = {}
        self.games = None

    def restore(self, has_fallback):
        try:
            path = self.legacy if self.legacy is not None and not self.path.is_file() else self.path
            cached = read_json(path)
            if cached.get("url") == self.url:
                if cached.get("catalog") is not None:
                    self.games = parse_shared_catalog(cached["catalog"])
                self.stored = cached
                if path == self.path:
                    self.persisted = cached
        except CATALOG_ERRORS:
            pass
        retry_at = self.stored.get("retryAt")
        cooldown = retry_at - time() if type(retry_at) in {int, float} else 0
        jitter = uniform(0, self.policy.startup_jitter) if has_fallback or self.games is not None else 0
        self.next_check = monotonic() + max(jitter, cooldown)

    def save(self, data, logger):
        self.stored = data
        if data == self.persisted:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_state(self.path, data)
        except OSError as error:
            logger.warning("Shared catalog cache write failed: %s", type(error).__name__)
        else:
            self.persisted = data

    def defer(self, error, logger):
        minimum = 0
        reason = type(error).__name__
        if isinstance(error, HTTPError):
            reason = f"HTTP {error.code}"
            minimum = retry_after(error.headers.get("Retry-After"), numeric_limit=None) if error.headers else 0
            error.close()
        failures = self.stored.get("failures", 0)
        failures = min(failures + 1, 16) if type(failures) is int and failures >= 0 else 1
        backoff = min(self.policy.retry_max, self.policy.retry_base * 2 ** (failures - 1))
        delay = max(minimum or 0, backoff) + uniform(0, min(self.policy.jitter, backoff))
        self.next_check = monotonic() + delay
        self.save({**self.stored, "url": self.url, "retryAt": time() + delay, "failures": failures}, logger)
        logger.warning("Shared catalog refresh failed: %s; next check in %.0f s", reason, delay)

    def snapshot(self, logger, *, has_fallback):
        # Serve the current copy to concurrent readers while another request refreshes it.
        if self.games is not None and self.lock.locked():
            return self.games
        with self.lock:
            if self.next_check is None:
                self.restore(has_fallback)
            if monotonic() < self.next_check:
                return self.games
            previous = self.stored.get("catalog")
            stored_validators = self.stored.get("validators")
            validators = cache_validators(stored_validators) if previous is not None and isinstance(stored_validators, dict) else {}
            try:
                data, received_validators = fetch_catalog(self.url, validators)
                if data is None:
                    if previous is None or not validators:
                        raise ValueError("Catalog returned 304 without a conditional snapshot")
                    data = previous
                    received_validators = {**validators, **received_validators}
                if data is not previous:
                    self.games = parse_shared_catalog(data)
            except CATALOG_ERRORS as error:
                self.defer(error, logger)
            else:
                self.next_check = monotonic() + self.policy.interval + uniform(0, self.policy.jitter)
                self.save({"url": self.url, "catalog": data, "validators": received_validators}, logger)
            return self.games


@lru_cache(maxsize=4)
def remote_source(url, runtime, policy):
    cache_name = sha256(url.encode("utf-8")).hexdigest() + ".json"
    return RemoteCatalog(url, runtime / "catalog-cache" / cache_name, policy, legacy=runtime / "catalog-cache.json")


def load_library(root, runtime, config, logger):
    local = config.get("catalog")
    url = config.get("catalogUrl")
    default_url = root / "catalog-url.txt"
    if not url and not local and default_url.is_file():
        url = default_url.read_text(encoding="utf-8").strip()
    bundled = root / "catalog.json"
    if url:
        with SOURCE_LOCK:
            source = remote_source(url, runtime, CatalogRefresh.from_config(config))
        remote = source.snapshot(logger or logging.getLogger(__name__), has_fallback=bool(local or bundled.is_file()))
        if remote is not None:
            return remote, True
    if local:
        local_data = read_json(Path(local))
        if local_data.get("schemaVersion") == 1 and bundled.is_file():
            base = read_json(bundled)
            if base.get("schemaVersion") == 2:
                games = parse_catalog(base)
                for appid, record in parse_catalog(local_data).items():
                    games[appid] = {**games.get(appid, {}), **record}
                return games, True
        return parse_catalog(local_data), local_data.get("schemaVersion") == 2
    if not bundled.is_file():
        return {}, False
    data = read_json(bundled)
    return parse_catalog(data), data.get("schemaVersion") == 2
