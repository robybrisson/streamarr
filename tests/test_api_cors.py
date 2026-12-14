"""Tests: GET /api/health and CORS support on the API (live HTTP server)."""

import http.client
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock

from streamarr.api import Handler, StreamarrAPI


class CorsTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fd, cls.db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        Handler.api = StreamarrAPI(player=MagicMock(), library=MagicMock(),
                                   db_path=cls.db)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        os.unlink(cls.db)

    def _request(self, method, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        headers = dict(resp.getheaders())
        conn.close()
        return resp.status, headers, body

    def test_health_returns_ok(self):
        status, headers, body = self._request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, b'{"status": "ok"}')

    def test_no_cors_header_by_default(self):
        status, headers, _ = self._request(
            "GET", "/api/health", {"Origin": "http://evil.example"})
        self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_configured_origin_is_echoed(self):
        Handler.cors_origins = ("http://localhost:5173",)
        try:
            _, headers, _ = self._request(
                "GET", "/api/health", {"Origin": "http://localhost:5173"})
            self.assertEqual(headers.get("Access-Control-Allow-Origin"),
                             "http://localhost:5173")
            _, headers, _ = self._request(
                "GET", "/api/health", {"Origin": "http://evil.example"})
            self.assertNotIn("Access-Control-Allow-Origin", headers)
        finally:
            Handler.cors_origins = ()

    def test_options_preflight_allows_token_header(self):
        Handler.cors_origins = ("http://localhost:5173",)
        try:
            status, headers, _ = self._request(
                "OPTIONS", "/api/play", {"Origin": "http://localhost:5173"})
        finally:
            Handler.cors_origins = ()
        self.assertEqual(status, 204)
        self.assertIn("POST", headers.get("Access-Control-Allow-Methods", ""))
        self.assertIn("X-Streamarr-Token",
                      headers.get("Access-Control-Allow-Headers", ""))


class TokenTestCase(CorsTestCase):
    """api_token: required everywhere except health and the picker."""

    def setUp(self):
        Handler.token = "t0ken"

    def tearDown(self):
        Handler.token = None

    def test_health_stays_open(self):
        status, _, _ = self._request("GET", "/api/health")
        self.assertEqual(status, 200)

    def test_picker_page_stays_open(self):
        status, _, _ = self._request("GET", "/")
        self.assertEqual(status, 200)

    def test_missing_token_is_401(self):
        for method, path in (("GET", "/api/jobs"), ("POST", "/api/play")):
            status, _, body = self._request(method, path)
            self.assertEqual(status, 401, path)
            self.assertIn(b"token", body)

    def test_wrong_token_is_401(self):
        status, _, _ = self._request(
            "GET", "/api/jobs", {"X-Streamarr-Token": "nope"})
        self.assertEqual(status, 401)

    def test_right_token_passes(self):
        status, _, _ = self._request(
            "GET", "/api/jobs", {"X-Streamarr-Token": "t0ken"})
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
