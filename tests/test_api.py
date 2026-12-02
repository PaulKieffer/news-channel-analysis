"""Tests for the API wrapper using HttpMockSequence (no network, no key)."""

import json
import unittest
from unittest import mock

from googleapiclient.http import HttpMockSequence

from collect.api import ApiError, QuotaExceeded, YouTubeAPI


def error_body(code, reason):
    return json.dumps({"error": {"code": code, "message": reason,
                                 "errors": [{"reason": reason, "message": reason}]}})


class ApiTest(unittest.TestCase):
    def api(self, *responses):
        return YouTubeAPI(http=HttpMockSequence(list(responses)), max_retries=3)

    def test_success_returns_json_and_counts_call(self):
        api = self.api(({"status": "200"}, json.dumps({"items": [{"id": "UC1"}]})))
        self.assertEqual(api.get("channels", part="snippet", id="UC1", pageToken=None),
                         {"items": [{"id": "UC1"}]})
        self.assertEqual(api.calls, 1)

    def test_quota_exceeded(self):
        api = self.api(({"status": "403"}, error_body(403, "quotaExceeded")))
        with self.assertRaises(QuotaExceeded):
            api.get("videos", part="snippet", id="x")
        self.assertEqual(api.calls, 1)

    def test_other_error(self):
        api = self.api(({"status": "404"}, error_body(404, "playlistNotFound")))
        with self.assertRaisesRegex(ApiError, "404.*playlistNotFound"):
            api.get("playlistItems", part="contentDetails", playlistId="UUx")

    @mock.patch("googleapiclient.http.time.sleep")
    def test_retries_server_error(self, _sleep):
        api = self.api(({"status": "503"}, error_body(503, "backendError")),
                       ({"status": "200"}, json.dumps({"items": []})))
        self.assertEqual(api.get("videos", part="snippet", id="x"), {"items": []})


if __name__ == "__main__":
    unittest.main()
