import hashlib
import logging
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from src.backend.downloads import Cancelled, DownloadError, DownloadJob
from src.backend.voiceovers import get_archive

PAYLOAD = bytes(range(256)) * 8192


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlsplit(self.path).path
        requested_range = self.headers.get("Range")
        self.server.requests.append((path, requested_range))
        try:
            self.server.routes[path](self, requested_range)
        except ConnectionError:
            pass

    def log_message(self, format, *args):
        pass

    def reply(self, code, body=b"", **headers):
        self.send_response(code)
        for key, value in headers.items():
            self.send_header(key.replace("_", "-"), str(value))
        self.end_headers()
        self.wfile.write(body)


def archive(handler, requested_range, *, pace=0):
    offset = int(requested_range[6:-1]) if requested_range else 0
    headers = {"Content_Type": "application/zip", "Content_Length": len(PAYLOAD) - offset}
    if offset:
        headers["Content_Range"] = f"bytes {offset}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}"
    handler.reply(206 if offset else 200, **headers)
    for index in range(offset, len(PAYLOAD), 32 * 1024):
        handler.wfile.write(PAYLOAD[index:index + 32 * 1024])
        if pace:
            time.sleep(pace)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.destination = self.root / "voice.part"
        self.job = DownloadJob("123", "studio/1", logging.getLogger("test.downloads"))
        try:
            self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        except OSError as error:
            self.fail(f"Could not open the loopback HTTP test server: {error}")
        self.server.routes = {}
        self.server.requests = []
        self.addCleanup(self.server.server_close)
        Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        # Only the test transport is cleartext and all test addresses are on loopback.
        self.enterContext(patch("src.backend.downloads.https", side_effect=lambda url: url if url.startswith(self.base + "/") else None))

    def download(self, *paths):
        package = {
            "bytes": len(PAYLOAD), "sha256": hashlib.sha256(PAYLOAD).hexdigest(), "file": "voice.zip",
            "urls": [self.base + path for path in paths],
        }
        get_archive(package, self.root, self.destination, self.job)

    def events(self):
        return "\n".join(event["message"] for event in self.job.status()["events"])

    def wait_for(self, condition, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.01)
        self.fail(f"Unexpected download state: {self.job.status()}")

    def test_permanent_errors_bad_content_and_mirror_fallback(self):
        self.server.routes = {
            "/expired": lambda handler, _: handler.reply(410),
            "/denied": lambda handler, _: handler.reply(403),
            "/html": lambda handler, _: handler.reply(200, b"<html>", Content_Type="text/html"),
            "/size": lambda handler, _: handler.reply(200, b"small", Content_Length=5),
            "/zip": archive,
        }
        self.download("/expired?signature=private", "/denied", "/html", "/size", "/zip")
        self.assertEqual(self.destination.read_bytes(), PAYLOAD)
        self.assertEqual([path for path, _ in self.server.requests], ["/expired", "/denied", "/html", "/size", "/zip"])
        for message in ("HTTP 410", "HTTP 403", "вместо ZIP", "Размер ответа"):
            self.assertIn(message, self.events())
        self.assertNotIn("signature=private", self.events())

    def test_429_retry_after_and_server_error(self):
        def rate_limit(handler, requested_range):
            match len(self.server.requests):
                case 1:
                    handler.reply(429, Retry_After="1")
                case 2:
                    handler.reply(503, Retry_After="0")
                case _:
                    archive(handler, requested_range)

        self.server.routes["/zip"] = rate_limit
        with ThreadPoolExecutor() as executor:
            future = executor.submit(self.download, "/zip")
            self.wait_for(lambda: self.job.status()["retrySeconds"] == 1)
            self.assertEqual(self.job.status()["phase"], "retrying")
            self.assertEqual(len(self.server.requests), 1)
            future.result(timeout=4)
        self.assertEqual(len(self.server.requests), 3)
        self.assertIn("HTTP 429", self.events())
        self.assertIn("HTTP 503", self.events())

    def test_broken_connection_resumes_by_range(self):
        def broken(handler, requested_range):
            if not requested_range:
                handler.reply(200, PAYLOAD[:65_536], Content_Length=len(PAYLOAD))
            else:
                archive(handler, requested_range)

        self.server.routes["/zip"] = broken
        self.download("/zip")
        self.assertEqual(self.server.requests, [("/zip", None), ("/zip", "bytes=65536-")])
        self.assertEqual(self.destination.read_bytes(), PAYLOAD)
        self.assertIn("оборвал загрузку", self.events())

    def test_read_timeout_is_reported_and_retried(self):
        def slow_header(handler, requested_range):
            if len(self.server.requests) == 1:
                time.sleep(0.3)
            archive(handler, requested_range)

        self.server.routes["/zip"] = slow_header
        with patch("src.backend.downloads.TIMEOUT", 0.15):
            self.download("/zip")
        self.assertEqual(self.destination.read_bytes(), PAYLOAD)
        self.assertIn("слишком долго", self.events())

    def test_pause_resume_and_cancel_on_slow_connection(self):
        self.server.routes["/zip"] = lambda handler, requested_range: archive(handler, requested_range, pace=0.03)
        with ThreadPoolExecutor() as executor:
            future = executor.submit(self.download, "/zip")
            try:
                self.wait_for(lambda: self.job.status()["received"] > 0)
                self.assertGreater(self.job.status()["speed"], 0)
                self.job.command("pause")
                self.wait_for(lambda: self.job.status()["phase"] == "paused")
                saved = self.destination.stat().st_size
                self.assertEqual(self.job.status()["received"], saved)
                time.sleep(0.08)
                self.assertEqual(self.destination.stat().st_size, saved)
                self.job.command("resume")
                self.wait_for(lambda: len(self.server.requests) == 2)
                self.assertEqual(self.server.requests[-1], ("/zip", f"bytes={saved}-"))
            finally:
                if not future.done():
                    self.job.command("cancel")
            with self.assertRaises(Cancelled):
                future.result(timeout=3)

    def test_server_without_range_restarts_valid_archive(self):
        self.destination.write_bytes(b"previous partial")
        self.server.routes["/zip"] = lambda handler, _: archive(handler, None)
        self.download("/zip")
        self.assertEqual(self.server.requests, [("/zip", "bytes=16-")])
        self.assertEqual(self.destination.read_bytes(), PAYLOAD)
        self.assertIn("не поддержал докачку", self.events())

    def test_wrong_range_restarts_and_corrupt_package_is_rejected(self):
        self.destination.write_bytes(PAYLOAD[:16])

        def wrong_range(handler, requested_range):
            if requested_range:
                handler.reply(206, Content_Range="bytes 1-3/4")
            else:
                handler.reply(200, b"!" * len(PAYLOAD), Content_Length=len(PAYLOAD))

        self.server.routes["/zip"] = wrong_range
        with self.assertRaisesRegex(DownloadError, "SHA-256"):
            self.download("/zip")
        self.assertEqual(self.server.requests, [("/zip", "bytes=16-"), ("/zip", None)])
        self.assertFalse(self.destination.exists())

    def test_no_space_does_not_retry_or_write(self):
        self.server.routes["/zip"] = archive
        with patch("src.backend.downloads.shutil.disk_usage", return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(OSError, "места"):
                self.download("/zip")
        self.assertEqual(len(self.server.requests), 1)
        self.assertFalse(self.destination.exists())
