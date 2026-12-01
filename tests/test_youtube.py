import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from game_review_radar.youtube import LetsPlay, YouTubeApiError, YouTubeClient


def _response(payload):
    return io.BytesIO(json.dumps(payload).encode())


def _search_item(video_id, title, *, live="none"):
    return {"id": {"videoId": video_id}, "snippet": {"title": title, "liveBroadcastContent": live}}


class YouTubeClientTests(unittest.TestCase):
    def setUp(self):
        self.client = YouTubeClient("in-memory-unit-test-key")

    @patch("game_review_radar.youtube.urlopen")
    def test_selects_most_viewed_eligible_video_across_searches(self, send):
        send.side_effect = [
            _response(
                {
                    "items": [
                        _search_item("trailer0001", "Distant Coast Official Trailer"),
                        _search_item("similar0012", "Distant Coastal Let's Play"),
                        _search_item("english0001", "Distant Coast — Let's Play"),
                        _search_item("silent00001", "Distant Coast Walkthrough No Commentary"),
                        _search_item("onair000001", "Distant Coast Let's Play", live="live"),
                    ]
                }
            ),
            _response({"items": [{"id": "english0001", "statistics": {"viewCount": "999"}}]}),
            _response({"items": [_search_item("russian0001", "Distant Coast — Летсплей")]}),
            _response({"items": [{"id": "russian0001", "statistics": {"viewCount": "1200"}}]}),
        ]
        result = self.client.find_lets_play("Distant Coast")
        self.assertEqual(LetsPlay("russian0001", "Distant Coast — Летсплей", 1200), result)
        self.assertEqual("https://www.youtube.com/watch?v=russian0001", result.url)

        search_request = send.call_args_list[0].args[0]
        self.assertEqual("in-memory-unit-test-key", search_request.get_header("X-goog-api-key"))
        search_params = parse_qs(urlsplit(search_request.full_url).query)
        self.assertEqual(["viewCount"], search_params["order"])
        self.assertNotIn("key", search_params)
        stats_request = send.call_args_list[1].args[0]
        self.assertEqual(["english0001"], parse_qs(urlsplit(stats_request.full_url).query)["id"])

    @patch("game_review_radar.youtube.urlopen")
    def test_continues_to_next_page_when_statistics_are_missing(self, send):
        send.side_effect = [
            _response(
                {
                    "nextPageToken": "next",
                    "items": [_search_item("removed0001", "Distant Coast Walkthrough")],
                }
            ),
            _response({"items": []}),
            _response({"items": [_search_item("english0001", "Distant Coast Let's Play")]}),
            _response({"items": [{"id": "english0001", "statistics": {"viewCount": "23"}}]}),
            _response({"items": []}),
        ]
        result = self.client.find_lets_play("Distant Coast")
        self.assertEqual("english0001", result.video_id)
        next_request = send.call_args_list[2].args[0]
        self.assertEqual(["next"], parse_qs(urlsplit(next_request.full_url).query)["pageToken"])

    @patch("game_review_radar.youtube.urlopen")
    def test_returns_none_for_empty_searches(self, send):
        send.side_effect = [_response({"items": []}), _response({"items": []})]
        self.assertIsNone(self.client.find_lets_play("Distant Coast"))
        self.assertEqual(2, send.call_count)

    @patch("game_review_radar.youtube.urlopen")
    def test_quota_error_preserves_reason_without_leaking_key(self, send):
        send.side_effect = HTTPError(
            "https://www.googleapis.com/youtube/v3/search",
            403,
            "Forbidden",
            None,
            _response(
                {
                    "error": {
                        "message": "in-memory-unit-test-key",
                        "errors": [{"reason": "quotaExceeded"}],
                    }
                }
            ),
        )
        with self.assertRaises(YouTubeApiError) as raised:
            self.client.find_lets_play("Distant Coast")
        self.assertEqual(403, raised.exception.status)
        self.assertEqual("quotaExceeded", raised.exception.reason)
        self.assertNotIn("in-memory-unit-test-key", str(raised.exception))

    @patch("game_review_radar.youtube.urlopen")
    def test_repeated_page_token_is_reported_as_error(self, send):
        send.side_effect = [
            _response({"nextPageToken": "same", "items": []}),
            _response({"nextPageToken": "same", "items": []}),
        ]
        with self.assertRaisesRegex(YouTubeApiError, "repeated a page token"):
            self.client.find_lets_play("Distant Coast")

    @patch("game_review_radar.youtube.urlopen")
    def test_missing_items_is_not_reported_as_empty_search(self, send):
        send.return_value = _response({})
        with self.assertRaisesRegex(YouTubeApiError, "no items list"):
            self.client.find_lets_play("Distant Coast")
