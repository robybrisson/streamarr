"""qBittorrent tuning: only differing, known settings are sent."""

import json
import unittest
import io
import urllib.parse
from contextlib import redirect_stdout
from unittest.mock import patch

from streamarr import api, config
from streamarr.downloader import QBittorrentClient


class FakeClient(QBittorrentClient):
    def __init__(self, current):
        super().__init__(base_url="http://qb", username="u", password="p")
        self.current = current
        self.posts = []

    def _request(self, method, path, data=None, _retried=False):
        if method == "GET":
            return 200, json.dumps(self.current).encode()
        fields = urllib.parse.parse_qs(data.decode())
        self.posts.append((path, json.loads(fields["json"][0])))
        return 200, b""


class ApplyPreferencesTest(unittest.TestCase):
    def test_sends_only_differences(self):
        client = FakeClient({"connection_speed": 30, "max_connec": 2000})
        changes = client.apply_preferences(
            {"connection_speed": 100, "max_connec": 2000})
        self.assertEqual(changes, {"connection_speed": 100})
        self.assertEqual(client.posts, [
            ("/api/v2/app/setPreferences", {"connection_speed": 100})])

    def test_nothing_to_do_sends_nothing(self):
        client = FakeClient({"connection_speed": 100})
        self.assertEqual(client.apply_preferences({"connection_speed": 100}), {})
        self.assertEqual(client.posts, [])

    def test_unknown_key_skipped(self):
        client = FakeClient({"connection_speed": 30})
        changes = client.apply_preferences(
            {"connection_speed": 100, "no_such_pref": 1})
        self.assertEqual(changes, {"connection_speed": 100})

    def test_empty_wanted(self):
        client = FakeClient({"connection_speed": 30})
        self.assertEqual(client.apply_preferences({}), {})
        self.assertEqual(client.posts, [])


class TuneOnStartTest(unittest.TestCase):
    def tearDown(self):
        config.reset()

    def _with(self, value):
        config.reset()
        config.load()
        config._CACHE["qbittorrent_preferences"] = value

    def test_applies_config(self):
        self._with({"connection_speed": 100})
        client = FakeClient({"connection_speed": 30})
        self.assertEqual(api.tune_qbittorrent(client),
                         {"connection_speed": 100})

    def test_env_json_string(self):
        self._with('{"connection_speed": 150}')
        client = FakeClient({"connection_speed": 30})
        self.assertEqual(api.tune_qbittorrent(client),
                         {"connection_speed": 150})

    def test_off_when_empty(self):
        self._with({})
        client = FakeClient({"connection_speed": 30})
        self.assertEqual(api.tune_qbittorrent(client), {})
        self.assertEqual(client.posts, [])

    def test_log_never_prints_preference_values(self):
        self._with({"web_ui_password": "s3cr3t-value",
                    "connection_speed": 100})
        client = FakeClient({"web_ui_password": "old",
                             "connection_speed": 30})
        out = io.StringIO()
        with redirect_stdout(out):
            api.tune_qbittorrent(client)
        logged = out.getvalue()
        self.assertIn("web_ui_password", logged)
        self.assertNotIn("s3cr3t-value", logged)
        self.assertNotIn("100", logged)

    def test_qbittorrent_down_does_not_raise(self):
        self._with({"connection_speed": 100})

        class Down(FakeClient):
            def _request(self, *a, **k):
                raise OSError("connection refused")

        with patch("builtins.print"):
            self.assertEqual(api.tune_qbittorrent(Down({})), {})


if __name__ == "__main__":
    unittest.main()
