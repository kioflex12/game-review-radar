"""Find the most-viewed eligible let's play in YouTube Data API results."""

import argparse
import json
import os
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from html import unescape
from typing import Any
from unicodedata import normalize
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

_API_ROOT = "https://www.googleapis.com/youtube/v3"
_SEARCH_TERMS = ("let's play", "летсплей")
_LETS_PLAY = re.compile(
    r"\b(?:let s play|lets play|walkthrough|playthrough|full gameplay|"
    r"летсплей\w*|летс плей\w*|прохождение\w*)\b"
)
_NON_LETS_PLAY = re.compile(
    r"\b(?:trailer|teaser|shorts|reaction|review|no commentary|"
    r"трейлер\w*|тизер\w*|обзор\w*|реакция\w*|без комментариев)\b"
)
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")


class YouTubeApiError(RuntimeError):
    """Report a transport or API error without exposing credentials or payloads."""

    def __init__(self, message: str, *, status: int | None = None, reason: str | None = None):
        self.status = status
        self.reason = reason
        super().__init__(message)


@dataclass(frozen=True)
class LetsPlay:
    video_id: str
    title: str
    view_count: int

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


def _normalized(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", normalize("NFKC", unescape(text)).casefold()))


def _matches(title: str, game_name: str) -> bool:
    # Exclude terms only outside the matched game title.
    padded_title = f" {_normalized(title)} "
    game_part = f" {game_name} "
    if game_part not in padded_title:
        return False
    context = padded_title.replace(game_part, " ", 1)
    return bool(_LETS_PLAY.search(context) and not _NON_LETS_PLAY.search(context))


def _google_error_reason(error: HTTPError) -> str | None:
    try:
        payload = json.load(error)
        reason = payload["error"]["errors"][0]["reason"]
    except (ValueError, KeyError, TypeError, IndexError):
        return None
    if isinstance(reason, str) and re.fullmatch(r"[a-zA-Z0-9_]{1,60}", reason):
        return reason
    return None


class YouTubeClient:
    """Search public videos using a server-side YouTube Data API key."""

    def __init__(
        self,
        api_key: str,
        *,
        timeout: float = 10.0,
        before_search: Callable[[], None] | None = None,
    ):
        self._api_key = api_key.strip()
        if not self._api_key:
            raise ValueError("A YouTube API key is required")
        self._timeout = timeout
        self._before_search = before_search

    def _get(self, resource: str, params: dict[str, str]) -> dict[str, Any]:
        request = Request(
            f"{_API_ROOT}/{resource}?{urlencode(params)}",
            headers={"Accept": "application/json", "X-Goog-Api-Key": self._api_key},
        )
        try:
            with urlopen(request, timeout=self._timeout) as response:
                payload = json.load(response)
        except HTTPError as error:
            reason = _google_error_reason(error)
            detail = f" ({reason})" if reason else ""
            raise YouTubeApiError(
                f"YouTube API returned HTTP {error.code}{detail}",
                status=error.code,
                reason=reason,
            ) from None
        except (URLError, TimeoutError, OSError):
            raise YouTubeApiError("YouTube API request failed") from None
        except ValueError:
            raise YouTubeApiError("YouTube API returned invalid JSON") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise YouTubeApiError("YouTube API response has no items list")
        return payload

    def _search(self, query: str, game_name: str) -> LetsPlay | None:
        params = {
            "part": "snippet",
            "type": "video",
            "order": "viewCount",
            "maxResults": "50",
            "q": query,
            "fields": "nextPageToken,items(id/videoId,snippet(title,liveBroadcastContent))",
        }
        seen_page_tokens = set()
        while True:
            if self._before_search is not None:
                self._before_search()
            page = self._get("search", params)
            titles = {}
            for entry in page["items"]:
                video_id = entry.get("id", {}).get("videoId", "")
                snippet = entry.get("snippet", {})
                title = snippet.get("title", "")
                if (
                    _VIDEO_ID.fullmatch(video_id)
                    and snippet.get("liveBroadcastContent", "none") == "none"
                    and _matches(title, game_name)
                ):
                    titles[video_id] = unescape(title)
            if titles:
                statistics = self._get(
                    "videos",
                    {
                        "part": "statistics",
                        "id": ",".join(titles),
                        "fields": "items(id,statistics/viewCount)",
                    },
                )
                candidates = []
                for item in statistics["items"]:
                    video_id = item.get("id")
                    view_count = item.get("statistics", {}).get("viewCount")
                    if (
                        video_id in titles
                        and isinstance(view_count, str)
                        and view_count.isdecimal()
                    ):
                        candidates.append(LetsPlay(video_id, titles[video_id], int(view_count)))
                if candidates:
                    return max(candidates, key=lambda video: (video.view_count, video.video_id))

            page_token = page.get("nextPageToken")
            if not page_token:
                return None
            if page_token in seen_page_tokens:
                raise YouTubeApiError("YouTube search repeated a page token")
            seen_page_tokens.add(page_token)
            params["pageToken"] = page_token

    def find_lets_play(self, game_title: str) -> LetsPlay | None:
        """Compare the leading eligible video from searches ordered by views."""
        game_name = _normalized(game_title)
        if not game_name:
            raise ValueError("A game title is required")
        leaders = []
        for term in _SEARCH_TERMS:
            video = self._search(f"{game_title.strip()} {term}", game_name)
            if video is not None:
                leaders.append(video)
        return max(leaders, key=lambda video: (video.view_count, video.video_id), default=None)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("game_title")
    args = parser.parse_args()
    api_key = os.environ.get("YOUTUBE_API_KEY")
    if not api_key or not api_key.strip():
        parser.exit(2, "YOUTUBE_API_KEY is required.\n")
    try:
        video = YouTubeClient(api_key).find_lets_play(args.game_title)
    except (ValueError, YouTubeApiError) as error:
        parser.exit(1, f"{error}\n")
    output = {**asdict(video), "url": video.url} if video else None
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
