import gzip
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError

from src.backend.catalog_store import (
    CatalogRefresh,
    RemoteCatalog,
    fetch_catalog,
    remote_source,
)


def snapshot(label="Ждёт исходник"):
    return {"schemaVersion": 2, "games": [{
        "appid": "220440", "title": "DmC Devil May Cry", "state": "waiting",
        "catalogStatus": {"state": "waiting", "label": label, "note": ""},
    }]}


class CatalogCacheTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "catalog-cache.json"
        self.url = "https://example.test/catalog.json"
        self.log = Mock()
        self.clock = 1000
        self.epoch = 2_000_000
        self.patch("monotonic", side_effect=lambda: self.clock)
        self.patch("time", side_effect=lambda: self.epoch + self.clock)
        self.policy = CatalogRefresh(interval=60, jitter=0, startup_jitter=0, retry_base=10, retry_max=40)

    def patch(self, name, **kwargs):
        mock = patch(f"src.backend.catalog_store.{name}", **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    def refresh(self, remote):
        return remote.snapshot(self.log, has_fallback=False)

    def test_validators_survive_restart_and_304_does_not_rewrite_snapshot(self):
        validators = {"ETag": '"v1"', "Last-Modified": "Thu, 01 Jan 1970 00:00:00 GMT"}
        fetch = self.patch("fetch_catalog", side_effect=[(snapshot(), validators), (None, validators)])
        remote = RemoteCatalog(self.url, self.path, self.policy)
        self.assertEqual(self.refresh(remote)["220440"]["title"], "DmC Devil May Cry")
        first_write = self.path.stat().st_mtime_ns
        self.clock += 61
        restarted = RemoteCatalog(self.url, self.path, self.policy)
        self.assertEqual(self.refresh(restarted)["220440"]["title"], "DmC Devil May Cry")
        fetch.assert_called_with(self.url, validators)
        self.assertEqual(self.path.stat().st_mtime_ns, first_write)

    def test_startup_jitter_with_bundled_fallback(self):
        policy = CatalogRefresh(interval=60, jitter=0, startup_jitter=120)
        self.patch("uniform", side_effect=lambda start, end: end)
        fetch = self.patch("fetch_catalog", return_value=(snapshot(), {}))
        remote = RemoteCatalog(self.url, self.path, policy)
        self.assertIsNone(remote.snapshot(self.log, has_fallback=True))
        fetch.assert_not_called()
        self.clock += 119
        self.assertIsNone(remote.snapshot(self.log, has_fallback=True))
        self.clock += 1
        self.assertIn("220440", remote.snapshot(self.log, has_fallback=True))
        fetch.assert_called_once()

    def test_retry_after_survives_restart_and_preserves_last_good(self):
        headers = Message()
        headers["Retry-After"] = "120"
        throttled = HTTPError(self.url, 429, "Too many requests", headers, BytesIO())
        fetch = self.patch("fetch_catalog", side_effect=[(snapshot(), {}), throttled, (snapshot("В работе"), {})])
        remote = RemoteCatalog(self.url, self.path, self.policy)
        self.refresh(remote)
        self.clock += 60
        self.assertEqual(self.refresh(remote)["220440"]["catalogStatus"]["label"], "Ждёт исходник")
        restarted = RemoteCatalog(self.url, self.path, self.policy)
        self.clock += 119
        self.assertIn("220440", self.refresh(restarted))
        self.assertEqual(fetch.call_count, 2)
        self.clock += 1
        self.assertEqual(self.refresh(restarted)["220440"]["catalogStatus"]["label"], "В работе")
        self.assertNotIn("retryAt", json.loads(self.path.read_text(encoding="utf-8")))

    def test_initial_failure_cooldown_persists_without_a_remote_snapshot(self):
        fetch = self.patch("fetch_catalog", side_effect=[OSError("offline"), (snapshot(), {})])
        remote = RemoteCatalog(self.url, self.path, self.policy)
        self.assertIsNone(self.refresh(remote))
        restarted = RemoteCatalog(self.url, self.path, self.policy)
        self.clock += 9
        self.assertIsNone(self.refresh(restarted))
        self.assertEqual(fetch.call_count, 1)
        self.clock += 1
        self.assertIn("220440", self.refresh(restarted))

    def test_changed_url_never_reuses_old_validators_or_data(self):
        fetch = self.patch("fetch_catalog", side_effect=[(snapshot(), {"ETag": '"v1"'}), (None, {})])
        self.refresh(RemoteCatalog(self.url, self.path, self.policy))
        new_url = "https://other.test/catalog.json"
        self.assertIsNone(self.refresh(RemoteCatalog(new_url, self.path, self.policy)))
        fetch.assert_called_with(new_url, {})

    def test_separate_sources_preserve_cooldown_across_configuration_switch(self):
        self.addCleanup(remote_source.cache_clear)
        alternate = "https://other.test/catalog.json"
        fetch = self.patch("fetch_catalog", side_effect=[OSError("offline"), (snapshot("Другой каталог"), {})])
        self.assertIsNone(self.refresh(remote_source(self.url, self.path.parent, self.policy)))
        self.assertIn("220440", self.refresh(remote_source(alternate, self.path.parent, self.policy)))
        remote_source.cache_clear()
        self.assertIsNone(self.refresh(remote_source(self.url, self.path.parent, self.policy)))
        self.assertEqual(fetch.call_count, 2)

    def test_legacy_cache_remains_usable_on_upgrade(self):
        validators = {"ETag": '"legacy"'}
        self.path.write_text(json.dumps({"url": self.url, "catalog": snapshot(), "validators": validators}),
                             encoding="utf-8")
        fetch = self.patch("fetch_catalog", return_value=(None, validators))
        self.assertIn("220440", self.refresh(remote_source(self.url, self.path.parent, self.policy)))
        fetch.assert_called_once_with(self.url, validators)

    def test_concurrent_requests_share_one_fetch(self):
        fetch = self.patch("fetch_catalog", return_value=(snapshot(), {}))
        remote = RemoteCatalog(self.url, self.path, self.policy)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.refresh(remote), range(25)))
        self.assertTrue(all("220440" in games for games in results))
        fetch.assert_called_once()

    def test_invalid_refresh_keeps_good_data_and_applies_exponential_backoff(self):
        self.patch("uniform", return_value=0)
        fetch = self.patch("fetch_catalog", side_effect=[(snapshot(), {}), ({"schemaVersion": 999}, {}),
                                                         OSError("offline"), (snapshot("В работе"), {})])
        remote = RemoteCatalog(self.url, self.path, self.policy)
        self.refresh(remote)
        self.clock += 60
        self.assertIn("220440", self.refresh(remote))
        self.clock += 10
        self.assertIn("220440", self.refresh(remote))
        self.clock += 19
        self.assertIn("220440", self.refresh(remote))
        self.assertEqual(fetch.call_count, 3)
        self.clock += 1
        self.assertEqual(self.refresh(remote)["220440"]["catalogStatus"]["label"], "В работе")

    def test_invalid_release_does_not_replace_last_working_catalog(self):
        previous = snapshot()
        malformed = snapshot("Готово")
        malformed["games"][0].update(state="ready", releases=[{"vendor": "rgmvo", "available": True}])
        self.patch("fetch_catalog", side_effect=[(previous, {"ETag": '"last-good"'}), (malformed, {})])
        remote = RemoteCatalog(self.url, self.path, self.policy)
        self.refresh(remote)
        self.clock += 60
        self.assertEqual(self.refresh(remote)["220440"]["catalogStatus"]["label"], "Ждёт исходник")
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["catalog"], previous)


class CatalogHttpTests(unittest.TestCase):
    def test_http_round_trip_sends_validator_and_handles_304(self):
        payload = json.dumps(snapshot()).encode()
        received = []

        class Endpoint(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                etag = self.headers.get("If-None-Match")
                received.append(etag)
                self.send_response(304 if etag == '"catalog-v1"' else 200)
                self.send_header("ETag", '"catalog-v1"')
                self.end_headers()
                if not etag:
                    self.wfile.write(payload)

        with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/catalog.json"
                with patch("src.backend.catalog_store.https", side_effect=lambda value: value):
                    data, validators = fetch_catalog(url, {})
                    cached, _ = fetch_catalog(url, validators)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(received, [None, '"catalog-v1"'])
        self.assertEqual(data, snapshot())
        self.assertIsNone(cached)

    def test_conditional_headers_and_304(self):
        opener = Mock()
        headers = Message()
        headers["ETag"] = '"latest"'
        body = BytesIO()
        opener.open.side_effect = HTTPError("https://example.test", 304, "Not Modified", headers, body)
        with patch("src.backend.catalog_store.build_opener", return_value=opener):
            result = fetch_catalog("https://example.test", {"ETag": '"latest"', "Last-Modified": "yesterday"})
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_header("If-none-match"), '"latest"')
        self.assertEqual(request.get_header("If-modified-since"), "yesterday")
        self.assertEqual(result, (None, {"ETag": '"latest"'}))
        self.assertTrue(body.closed)

    def test_gzip_support_and_decompressed_limit(self):
        payload = gzip.compress(json.dumps(snapshot()).encode())
        opener = Mock()
        opener.open.return_value = MagicMock()
        opener.open.return_value.__enter__.return_value = response = Mock(status=200)
        response.headers = {"Content-Encoding": "gzip"}
        response.read.return_value = payload
        with patch("src.backend.catalog_store.build_opener", return_value=opener):
            self.assertEqual(fetch_catalog("https://example.test", {})[0], snapshot())
            with patch("src.backend.catalog_store.CATALOG_LIMIT", len(payload)):
                with self.assertRaises(ValueError):
                    fetch_catalog("https://example.test", {})
