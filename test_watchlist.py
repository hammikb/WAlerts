"""Unit tests for the Supabase watchlist source (stdlib unittest, no deps).

Run locally:  python -m unittest test_watchlist -v
"""
import io
import json
import os
import unittest
import urllib.error
from contextlib import redirect_stderr
from unittest import mock

import walmart_dc_monitor as monitor


class FakeResponse:
    """Minimal stand-in for the urlopen context manager."""

    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


ROWS = [
    {"product_key": "17096902778"},
    {"product_key": "14803962651"},
    {"product_key": "not-a-number"},  # skipped: not a Walmart usItemId
    {"product_key": None},            # skipped
]

UNAUTH = urllib.error.HTTPError("https://x", 401, "Invalid API key", {}, None)


class FetchSupabaseItemsTest(unittest.TestCase):
    def test_returns_ids_from_product_key(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(ROWS)):
            ids, err = monitor.fetch_supabase_items("https://example.supabase.co", "k")
        self.assertEqual(ids, ["17096902778", "14803962651"])
        self.assertIsNone(err)

    def test_http_error_becomes_error_string(self):
        with mock.patch("urllib.request.urlopen", side_effect=UNAUTH):
            ids, err = monitor.fetch_supabase_items("https://example.supabase.co", "k")
        self.assertEqual(ids, [])
        self.assertIsNotNone(err)

    def test_query_targets_active_walmart_products(self):
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            seen["apikey"] = req.get_header("Apikey")
            return FakeResponse([])

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            monitor.fetch_supabase_items("https://example.supabase.co/", "secret123")
        self.assertIn("/rest/v1/products", seen["url"])
        self.assertIn("retailer=eq.walmart", seen["url"])
        self.assertIn("active=eq.true", seen["url"])
        self.assertEqual(seen["apikey"], "secret123")


ENV = {
    "SUPABASE_URL": "https://example.supabase.co",
    "SUPABASE_KEY": "***",
    "WATCHLIST_URL": "",
    "WALMART_ITEM_IDS": "99999999999",
    "INGEST_TOKEN": "",
}


def env_with(**overrides):
    env = dict(ENV)
    env.update(overrides)
    return env


class LoadWatchlistTest(unittest.TestCase):
    def test_supabase_takes_priority(self):
        with mock.patch.dict(os.environ, env_with(), clear=False):
            with mock.patch("urllib.request.urlopen", return_value=FakeResponse(ROWS)):
                with redirect_stderr(io.StringIO()):
                    ids, source = monitor.load_watchlist()
        self.assertEqual(ids, ["17096902778", "14803962651"])
        self.assertEqual(source, "supabase")

    def test_supabase_error_falls_back_to_item_ids(self):
        with mock.patch.dict(os.environ, env_with(), clear=False):
            with mock.patch("urllib.request.urlopen", side_effect=UNAUTH):
                with redirect_stderr(io.StringIO()):
                    ids, source = monitor.load_watchlist()
        self.assertEqual(ids, ["99999999999"])
        self.assertEqual(source, "WALMART_ITEM_IDS")

    def test_supabase_empty_falls_back_to_item_ids(self):
        # An RLS-blocked anon read returns 200 + [] -- indistinguishable from
        # an intentionally empty table, so fall back instead of monitoring 0.
        with mock.patch.dict(os.environ, env_with(), clear=False):
            with mock.patch("urllib.request.urlopen", return_value=FakeResponse([])):
                with redirect_stderr(io.StringIO()):
                    ids, source = monitor.load_watchlist()
        self.assertEqual(ids, ["99999999999"])
        self.assertEqual(source, "WALMART_ITEM_IDS")

    def test_no_supabase_env_uses_item_ids(self):
        with mock.patch.dict(os.environ, env_with(SUPABASE_URL="", SUPABASE_KEY="***"), clear=False):
            ids, source = monitor.load_watchlist()
        self.assertEqual(ids, ["99999999999"])
        self.assertEqual(source, "WALMART_ITEM_IDS")


if __name__ == "__main__":
    unittest.main()
