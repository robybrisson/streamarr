"""Tests: first-run web setup (discover, test, save) and setup mode."""

import http.client
import json
import os
import stat
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

from streamarr import config, firstrun
from streamarr.api import Handler, StreamarrAPI

KEY = "good-key"


class FakeStack(BaseHTTPRequestHandler):
    """One server that answers like Sonarr, Jellyfin and qBittorrent."""

    def log_message(self, *args):
        pass

    def _send(self, status, payload=None, text=None, headers=None):
        body = (text.encode() if text is not None
                else json.dumps(payload).encode() if payload is not None
                else b"")
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        arr_ok = self.headers.get("X-Api-Key") == KEY
        jf_ok = ('Token="' + KEY + '"') in (self.headers.get("Authorization") or "")
        if self.path == "/ping":
            return self._send(200, {"status": "OK"})
        if self.path == "/api/v3/system/status":
            return self._send(200, {"appName": "Sonarr", "version": "4.0"}) \
                if arr_ok else self._send(401)
        if self.path == "/api/v3/rootfolder" and arr_ok:
            return self._send(200, [{"path": "/data/media/tv"}])
        if self.path == "/api/v3/qualityprofile" and arr_ok:
            return self._send(200, [{"id": 4, "name": "HD-1080p"}])
        if self.path == "/System/Info/Public":
            return self._send(200, {"Id": "abc", "Version": "10.10"})
        if self.path == "/System/Info":
            return self._send(200, {"Version": "10.10",
                                    "ServerName": "box"}) \
                if jf_ok else self._send(401)
        if self.path == "/Library/VirtualFolders" and jf_ok:
            return self._send(200, [{"Name": "Streamarr",
                                     "Locations": ["/data/media/streamarr"]}])
        if self.path == "/api/v2/app/version":
            if self.headers.get("Cookie") == "SID=s1":
                return self._send(200, text="v5.0.0")
            return self._send(403, text="Forbidden")
        self._send(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode()
        if self.path == "/api/v2/auth/login":
            if "username=admin" in body and "password=pw" in body:
                return self._send(200, text="Ok.",
                                  headers={"Set-Cookie": "SID=s1; path=/"})
            return self._send(200, text="Fails.")
        self._send(404)


class StackTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = ThreadingHTTPServer(("127.0.0.1", 0), FakeStack)
        cls.url = f"http://127.0.0.1:{cls.stack.server_address[1]}"
        threading.Thread(target=cls.stack.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.stack.shutdown()
        cls.stack.server_close()


class ConnectionTests(StackTestCase):
    def test_sonarr_lists_folders_and_profiles(self):
        result = firstrun.test("sonarr", {"sonarr_url": self.url,
                                          "sonarr_api_key": KEY})
        self.assertTrue(result["ok"])
        self.assertEqual(result["root_folders"], ["/data/media/tv"])
        self.assertEqual(result["quality_profiles"],
                         [{"id": 4, "name": "HD-1080p"}])

    def test_sonarr_bad_key(self):
        with self.assertRaisesRegex(firstrun.SetupError, "rejected"):
            firstrun.test("sonarr", {"sonarr_url": self.url,
                                     "sonarr_api_key": "nope"})

    def test_wrong_app_is_named(self):
        with self.assertRaisesRegex(firstrun.SetupError, "not Radarr"):
            firstrun.test("radarr", {"radarr_url": self.url,
                                     "radarr_api_key": KEY})

    def test_key_from_config_xml(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.xml")
            with open(path, "w") as fh:
                fh.write(f"<Config><ApiKey>{KEY}</ApiKey></Config>")
            result = firstrun.test("sonarr", {"sonarr_url": self.url,
                                              "sonarr_config": path})
        self.assertTrue(result["ok"])

    def test_unreachable(self):
        with self.assertRaisesRegex(firstrun.SetupError, "could not reach"):
            firstrun.test("sonarr", {"sonarr_url": "http://127.0.0.1:9",
                                     "sonarr_api_key": KEY})

    def test_jellyfin(self):
        result = firstrun.test("jellyfin", {"jellyfin_url": self.url,
                                            "jellyfin_api_key": KEY})
        self.assertEqual(result["version"], "10.10")
        self.assertNotIn("warning", result)

    def test_qbittorrent_login(self):
        result = firstrun.test("qbittorrent", {
            "qbittorrent_url": self.url, "qbittorrent_username": "admin",
            "qbittorrent_password": "pw"})
        self.assertEqual(result["version"], "v5.0.0")
        with self.assertRaisesRegex(firstrun.SetupError, "rejected"):
            firstrun.test("qbittorrent", {
                "qbittorrent_url": self.url,
                "qbittorrent_username": "admin",
                "qbittorrent_password": "bad"})

    def test_bad_url(self):
        with self.assertRaises(firstrun.SetupError):
            firstrun.test("sonarr", {"sonarr_url": "ftp://x",
                                     "sonarr_api_key": KEY})

    def test_probe_identifies_services(self):
        self.assertTrue(firstrun._looks_like("jellyfin", self.url))
        self.assertTrue(firstrun._looks_like("sonarr", self.url))
        self.assertTrue(firstrun._looks_like("qbittorrent", self.url))
        self.assertFalse(firstrun._looks_like("jellyfin",
                                              "http://127.0.0.1:9"))


class DiscoverTests(unittest.TestCase):
    def test_first_matching_host_wins(self):
        def probe(service, base):
            return base in ("http://sonarr:8989", "http://gluetun:8080",
                            "http://192.168.1.100:8096")
        found = firstrun.discover("192.168.1.100", probe=probe)
        self.assertEqual(found["sonarr"]["url"], "http://sonarr:8989")
        self.assertEqual(found["qbittorrent"]["url"], "http://gluetun:8080")
        self.assertEqual(found["jellyfin"]["url"],
                         "http://192.168.1.100:8096")
        self.assertIsNone(found["radarr"]["url"])

    def test_mounted_config_xml_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "radarr"))
            with open(os.path.join(tmp, "radarr", "config.xml"), "w") as fh:
                fh.write("<Config><ApiKey>k</ApiKey></Config>")
            with patch.object(firstrun, "CONFIG_XML_ROOT", tmp):
                found = firstrun.discover(probe=lambda s, b: False)
        self.assertTrue(found["radarr"]["config"].endswith("config.xml"))
        self.assertIsNone(found["sonarr"]["config"])


class SaveTests(unittest.TestCase):
    def setUp(self):
        firstrun._pending_secrets.clear()

    def test_merge_keeps_unknown_keys_and_blank_secrets(self):
        existing = {"sonarr_api_key": "old", "qos_enabled": False,
                    "range_secret": "keep-me", "jellyfin_url": "http://a"}
        data = firstrun.build_config({
            "sonarr_url": "sonarr:8989", "sonarr_api_key": "",
            "qbittorrent_url": "http://qbittorrent:8080",
            "sonarr_quality_profile_id": "4"}, existing)
        self.assertEqual(data["sonarr_api_key"], "old")
        self.assertFalse(data["qos_enabled"])
        self.assertEqual(data["range_secret"], "keep-me")
        self.assertEqual(data["sonarr_url"], "http://sonarr:8989")
        self.assertEqual(data["sonarr_quality_profile_id"], 4)
        self.assertTrue(data["setup_complete"])

    def test_new_config_gets_range_secret(self):
        data = firstrun.build_config({"jellyfin_url": "http://jf:8096",
                                      "qbittorrent_url": "http://q:8080"},
                                     {"range_secret": "CHANGE-ME-x"})
        self.assertGreater(len(data["range_secret"]), 20)
        self.assertTrue(data["jellyfin_auth"])

    def test_config_xml_replaces_typed_key(self):
        data = firstrun.build_config({
            "jellyfin_url": "http://jf", "qbittorrent_url": "http://q",
            "radarr_config": "/arr/radarr/config.xml"},
            {"radarr_api_key": "typed"})
        self.assertIsNone(data["radarr_api_key"])
        self.assertEqual(data["radarr_config"], "/arr/radarr/config.xml")

    def test_jellyfin_url_required(self):
        with self.assertRaises(firstrun.SetupError):
            firstrun.build_config({"qbittorrent_url": "http://q"}, {})

    def test_pending_created_key_is_saved(self):
        firstrun._pending_secrets["jellyfin_api_key"] = "created"
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sub", "config.json")
            firstrun.save({"jellyfin_url": "http://jf",
                           "qbittorrent_url": "http://q"}, path=path)
            with open(path) as fh:
                data = json.load(fh)
            mode = stat.S_IMODE(os.stat(path).st_mode)
        self.assertEqual(data["jellyfin_api_key"], "created")
        self.assertEqual(mode, 0o600)
        self.assertEqual(firstrun._pending_secrets, {})


class HttpTests(StackTestCase):
    """The setup routes through the real API handler."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        fd, cls.db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        Handler.api = StreamarrAPI(player=MagicMock(), library=MagicMock(),
                                   db_path=cls.db)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        os.unlink(cls.db)
        super().tearDownClass()

    def setUp(self):
        self.saved = (Handler.token, Handler.jellyfin_auth)

    def tearDown(self):
        Handler.token, Handler.jellyfin_auth = self.saved

    def _call(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        payload = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=payload, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, dict(resp.getheaders()), data

    def test_setup_mode_redirects_and_blocks(self):
        with patch.object(firstrun, "is_configured", return_value=False), \
                patch.object(firstrun, "SETUP_MODE", True):
            status, headers, _ = self._call("GET", "/")
            self.assertEqual(status, 302)
            self.assertEqual(headers["Location"], "/setup")
            status, _, body = self._call("GET", "/api/search?q=x")
            self.assertEqual(status, 503)
            status, _, body = self._call("GET", "/api/health")
            self.assertTrue(json.loads(body)["setup_required"])
            status, _, body = self._call("GET", "/setup")
            self.assertEqual(status, 200)
            self.assertIn(b"Streamarr setup", body)

    def test_setup_mode_tests_without_sign_in(self):
        with patch.object(firstrun, "is_configured", return_value=False):
            status, _, body = self._call("POST", "/api/setup/test", {
                "service": "sonarr",
                "fields": {"sonarr_url": self.url, "sonarr_api_key": KEY}})
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["ok"])

    def test_configured_needs_admin(self):
        auth = MagicMock()
        auth.user.side_effect = lambda t: (
            {"Policy": {"IsAdministrator": True}} if t == "admin"
            else {"Policy": {"IsAdministrator": False}} if t == "viewer"
            else None)
        Handler.token, Handler.jellyfin_auth = None, auth
        req = {"service": "sonarr",
               "fields": {"sonarr_url": self.url, "sonarr_api_key": KEY}}
        with patch.object(firstrun, "is_configured", return_value=True):
            status, _, body = self._call("GET", "/api/setup/state")
            self.assertEqual(json.loads(body),
                             {"configured": True, "sign_in_required": True})
            status, _, _ = self._call("POST", "/api/setup/test", req,
                                      {"X-Emby-Token": "viewer"})
            self.assertEqual(status, 401)
            status, _, _ = self._call("POST", "/api/setup/test", req,
                                      {"X-Emby-Token": "admin"})
            self.assertEqual(status, 200)

    def test_state_never_returns_secrets(self):
        config.reset()
        try:
            with patch.dict(os.environ, {"STREAMARR_SONARR_API_KEY":
                                         "very-secret"}), \
                    patch.object(firstrun, "is_configured",
                                 return_value=False):
                status, _, body = self._call("GET", "/api/setup/state")
        finally:
            config.reset()
        self.assertEqual(status, 200)
        self.assertNotIn(b"very-secret", body)
        self.assertTrue(json.loads(body)["secrets_set"]["sonarr_api_key"])


class SpeedTests(unittest.TestCase):
    def test_tuning_scales_with_line(self):
        slow = firstrun.tuning(100)
        fast = firstrun.tuning(1500)
        self.assertEqual(slow["race_size"], 4)
        self.assertEqual(fast["race_size"], 12)
        # 1500 Mbps, 20% headroom -> 1200 usable, a quarter in KB/s.
        self.assertEqual(fast["qos_background_kbps"], 37500)
        self.assertEqual(firstrun.tuning(5)["qos_background_kbps"], 512)
        self.assertEqual(firstrun.tuning(100, 50)["line_headroom_percent"],
                         50)
        with self.assertRaises(firstrun.SetupError):
            firstrun.tuning(0)

    def test_save_applies_tuning(self):
        data = firstrun.build_config({
            "jellyfin_url": "http://jf", "qbittorrent_url": "http://q",
            "line_mbps": "1000", "line_headroom_percent": "10"}, {})
        self.assertEqual(data["line_mbps"], 1000)
        self.assertEqual(data["line_headroom_percent"], 10)
        self.assertEqual(data["qos_background_kbps"], 28125)
        self.assertEqual(data["race_size"], 12)

    def test_speedtest_counts_bytes(self):
        class Resp:
            def __init__(self):
                self.left = 10

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n):
                self.left -= 1
                return b"x" * 65536 if self.left > 0 else b""

        result = firstrun.speedtest(seconds=0.3, streams=2,
                                    opener=lambda req, timeout: Resp())
        self.assertGreater(result["bytes"], 0)
        self.assertGreater(result["mbps"], 0)

    def test_speedtest_failure(self):
        def broken(req, timeout):
            raise OSError("no network")
        with self.assertRaises(firstrun.SetupError):
            firstrun.speedtest(seconds=0.2, streams=1, opener=broken)


if __name__ == "__main__":
    unittest.main()
