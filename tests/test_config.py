"""Tests for streamarr.config — defaults, env overrides, file overrides.

The tests load the config explicitly (config.load(path=...)) so they
never depend on a real config.json on the machine running them.
"""

import json
import os
import tempfile
import unittest
from unittest import mock

from streamarr import config


class TestConfig(unittest.TestCase):
    def setUp(self):
        config.reset()

    def tearDown(self):
        config.reset()

    def test_defaults_without_file_or_env(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.object(
                    config, "_find_config_file", return_value=None):
                cfg = config.load()
        self.assertEqual(cfg["jellyfin_url"],
                         "http://192.168.1.100:8096")
        self.assertEqual(cfg["sonarr_url"], "http://192.168.1.100:8989")
        self.assertEqual(cfg["radarr_url"], "http://192.168.1.100:7878")
        self.assertEqual(cfg["api_port"], 8902)
        self.assertEqual(cfg["range_port"], 8901)
        self.assertIsNone(cfg["range_host"])
        self.assertIsNone(cfg["api_token"])
        self.assertTrue(cfg["jellyfin_auth"])
        self.assertIsNone(cfg["range_secret"])
        self.assertTrue(cfg["allow_legacy_paths"])
        self.assertIsNone(cfg["jellyfin_api_key"])
        self.assertTrue(cfg["db_path"].endswith("streamarr.db"))

    def test_env_overrides_default(self):
        with mock.patch.dict(os.environ,
                             {"STREAMARR_JELLYFIN_URL":
                              "http://10.0.0.5:8096",
                              "STREAMARR_API_PORT": "9999"}, clear=True):
            with mock.patch.object(
                    config, "_find_config_file", return_value=None):
                cfg = config.load()
        self.assertEqual(cfg["jellyfin_url"], "http://10.0.0.5:8096")
        self.assertEqual(cfg["api_port"], 9999)
        self.assertIsInstance(cfg["api_port"], int)

    def test_file_overrides_default(self):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as handle:
            json.dump({"jellyfin_url": "http://10.0.0.9:8096",
                       "api_port": 7777}, handle)
            path = handle.name
        try:
            with mock.patch.dict(os.environ, {}, clear=True):
                cfg = config.load(path=path)
        finally:
            os.unlink(path)
        self.assertEqual(cfg["jellyfin_url"], "http://10.0.0.9:8096")
        self.assertEqual(cfg["api_port"], 7777)
        # Keys not in the file keep their defaults.
        self.assertEqual(cfg["range_port"], 8901)

    def test_env_overrides_file(self):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as handle:
            json.dump({"jellyfin_url": "http://10.0.0.9:8096"}, handle)
            path = handle.name
        try:
            with mock.patch.dict(
                    os.environ,
                    {"STREAMARR_JELLYFIN_URL": "http://10.0.0.5:8096"},
                    clear=True):
                cfg = config.load(path=path)
        finally:
            os.unlink(path)
        self.assertEqual(cfg["jellyfin_url"], "http://10.0.0.5:8096")

    def test_discovery_prefers_explicit_path(self):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as handle:
            json.dump({"api_port": 4321}, handle)
            path = handle.name
        try:
            with mock.patch.dict(
                    os.environ, {"STREAMARR_CONFIG": path}, clear=True):
                self.assertEqual(config._find_config_file(), path)
        finally:
            os.unlink(path)

    def test_bad_json_raises(self):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as handle:
            handle.write("{not json")
            path = handle.name
        try:
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(config.ConfigError):
                    config.load(path=path)
        finally:
            os.unlink(path)

    def test_non_object_json_raises(self):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as handle:
            handle.write("[1, 2, 3]")
            path = handle.name
        try:
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(config.ConfigError):
                    config.load(path=path)
        finally:
            os.unlink(path)

    def test_non_integer_port_raises(self):
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as handle:
            json.dump({"api_port": "not-a-port"}, handle)
            path = handle.name
        try:
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(config.ConfigError):
                    config.load(path=path)
        finally:
            os.unlink(path)

    def test_get_and_reset(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.object(
                    config, "_find_config_file", return_value=None):
                self.assertEqual(config.get("api_port"), 8902)
                self.assertEqual(config.get("missing_key", "fallback"),
                                 "fallback")
                self.assertEqual(config.get_int("range_port"), 8901)
        # reset() drops the cache, so a later load sees new env vars.
        with mock.patch.dict(os.environ,
                             {"STREAMARR_RANGE_PORT": "1234"}, clear=True):
            with mock.patch.object(
                    config, "_find_config_file", return_value=None):
                config.reset()
                self.assertEqual(config.get("range_port"), 1234)




class TestTypedGetters(unittest.TestCase):
    def tearDown(self):
        config.reset()

    def _load(self, env):
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(
                    config, "_find_config_file", return_value=None):
                config.reset()
                config.load()

    def test_list_from_env_is_comma_separated(self):
        self._load({"STREAMARR_CORS_ORIGINS": "http://a:1, http://b:2"})
        self.assertEqual(config.get_list("cors_origins"),
                         ["http://a:1", "http://b:2"])

    def test_bool_from_env(self):
        self._load({"STREAMARR_ALLOW_LEGACY_PATHS": "false"})
        self.assertFalse(config.get_bool("allow_legacy_paths"))


if __name__ == "__main__":
    unittest.main()
