"""Tests: signing in to Streamarr with a Jellyfin session token."""

import http.client
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock

from streamarr import jellyfin
from streamarr.api import Handler, JellyfinAuth, jellyfin_token

import test_api_cors

GOOD = "good-session-token"
USER = {"Name": "roby", "Id": "u1"}


class FakeJellyfin(BaseHTTPRequestHandler):
    """Answers /Users/Me and /Users/AuthenticateByName like Jellyfin."""

    calls = []

    def log_message(self, *args):
        pass

    def _send(self, status, payload=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        FakeJellyfin.calls.append(self.path)
        auth = self.headers.get("Authorization") or ""
        if self.path == "/Users/Me" and f'Token="{GOOD}"' in auth:
            self._send(200, USER)
        else:
            self._send(401)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if (self.path == "/Users/AuthenticateByName"
                and body == {"Username": "roby", "Pw": "pw"}
                and "Client=" in (self.headers.get("Authorization") or "")):
            self._send(200, {"AccessToken": GOOD, "User": USER})
        else:
            self._send(401)


class FakeJellyfinTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jf = ThreadingHTTPServer(("127.0.0.1", 0), FakeJellyfin)
        cls.jf_url = f"http://127.0.0.1:{cls.jf.server_address[1]}"
        threading.Thread(target=cls.jf.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.jf.shutdown()
        cls.jf.server_close()


class JellyfinClientTest(FakeJellyfinTestCase):
    def test_user_for_good_token(self):
        self.assertEqual(jellyfin.user_for_token(self.jf_url, GOOD), USER)

    def test_user_for_bad_token_is_none(self):
        self.assertIsNone(jellyfin.user_for_token(self.jf_url, "nope"))

    def test_token_with_quote_is_rejected_without_a_call(self):
        FakeJellyfin.calls.clear()
        self.assertIsNone(jellyfin.user_for_token(self.jf_url, 'a", x="'))
        self.assertEqual(FakeJellyfin.calls, [])

    def test_unreachable_jellyfin_raises(self):
        with self.assertRaises(jellyfin.JellyfinError):
            jellyfin.user_for_token("http://127.0.0.1:9", GOOD, timeout=2)

    def test_sign_in(self):
        self.assertEqual(jellyfin.sign_in(self.jf_url, "roby", "pw"),
                         (GOOD, USER))
        self.assertIsNone(jellyfin.sign_in(self.jf_url, "roby", "bad"))


class TokenHeaderTest(unittest.TestCase):
    def test_x_emby_token(self):
        self.assertEqual(jellyfin_token({"X-Emby-Token": " abc "}), "abc")

    def test_mediabrowser_authorization(self):
        header = ('MediaBrowser Client="Moonfin", Device="TV", '
                  'DeviceId="d", Version="1", Token="abc"')
        self.assertEqual(jellyfin_token({"Authorization": header}), "abc")

    def test_other_authorization_ignored(self):
        self.assertIsNone(jellyfin_token({"Authorization": 'Bearer Token="x"'}))
        self.assertIsNone(jellyfin_token({}))


class CacheTest(unittest.TestCase):
    def setUp(self):
        self.now = [0.0]
        self.lookup = MagicMock(side_effect=lambda url, t:
                                USER if t == GOOD else None)
        self.auth = JellyfinAuth("http://jf", ok_ttl=300, bad_ttl=30,
                                 lookup=self.lookup,
                                 clock=lambda: self.now[0])

    def test_good_token_cached_until_ttl(self):
        self.assertEqual(self.auth.user(GOOD), USER)
        self.now[0] = 299
        self.assertEqual(self.auth.user(GOOD), USER)
        self.assertEqual(self.lookup.call_count, 1)
        self.now[0] = 301
        self.auth.user(GOOD)
        self.assertEqual(self.lookup.call_count, 2)

    def test_bad_token_cached_briefly(self):
        self.assertIsNone(self.auth.user("bad"))
        self.now[0] = 29
        self.assertIsNone(self.auth.user("bad"))
        self.assertEqual(self.lookup.call_count, 1)
        self.now[0] = 31
        self.auth.user("bad")
        self.assertEqual(self.lookup.call_count, 2)

    def test_jellyfin_down_not_cached(self):
        self.lookup.side_effect = jellyfin.JellyfinError("down")
        for _ in range(2):
            with self.assertRaises(jellyfin.JellyfinError):
                self.auth.user(GOOD)
        self.assertEqual(self.lookup.call_count, 2)

    def test_tokens_stored_as_digests(self):
        self.auth.user(GOOD)
        self.assertNotIn(GOOD, repr(self.auth._cache))


class ApiWithJellyfinAuthTest(test_api_cors.CorsTestCase):
    """The live API with jellyfin_auth on, against a fake Jellyfin."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.jf = ThreadingHTTPServer(("127.0.0.1", 0), FakeJellyfin)
        threading.Thread(target=cls.jf.serve_forever, daemon=True).start()
        cls.jf_url = f"http://127.0.0.1:{cls.jf.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.jf.shutdown()
        cls.jf.server_close()
        super().tearDownClass()

    def setUp(self):
        Handler.jellyfin_auth = JellyfinAuth(self.jf_url)

    def tearDown(self):
        Handler.jellyfin_auth = None
        Handler.token = None

    def _post(self, path, payload, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        body = json.dumps(payload)
        conn.request("POST", path, body=body,
                     headers=dict({"Content-Type": "application/json"},
                                  **(headers or {})))
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, json.loads(data or b"null")

    def test_no_token_is_401(self):
        status, _, body = self._request("GET", "/api/jobs")
        self.assertEqual(status, 401)
        self.assertIn(b"Jellyfin", body)

    def test_jellyfin_token_passes(self):
        status, _, _ = self._request("GET", "/api/jobs",
                                     {"X-Emby-Token": GOOD})
        self.assertEqual(status, 200)

    def test_bad_jellyfin_token_is_401(self):
        status, _, _ = self._request("GET", "/api/jobs",
                                     {"X-Emby-Token": "nope"})
        self.assertEqual(status, 401)

    def test_api_token_still_works_for_scripts(self):
        Handler.token = "t0ken"
        status, _, _ = self._request("GET", "/api/jobs",
                                     {"X-Streamarr-Token": "t0ken"})
        self.assertEqual(status, 200)

    def test_health_and_picker_open(self):
        self.assertEqual(self._request("GET", "/api/health")[0], 200)
        self.assertEqual(self._request("GET", "/")[0], 200)

    def test_login_returns_jellyfin_token(self):
        status, data = self._post("/api/login",
                                  {"username": "roby", "password": "pw"})
        self.assertEqual(status, 200)
        self.assertEqual(data, {"token": GOOD, "user": "roby"})

    def test_login_wrong_password(self):
        status, data = self._post("/api/login",
                                  {"username": "roby", "password": "x"})
        self.assertEqual(status, 401)
        self.assertIn("error", data)

    def test_jellyfin_down_is_503(self):
        Handler.jellyfin_auth = JellyfinAuth("http://127.0.0.1:9")
        status, _, _ = self._request("GET", "/api/jobs",
                                     {"X-Emby-Token": GOOD})
        self.assertEqual(status, 503)


if __name__ == "__main__":
    unittest.main()
