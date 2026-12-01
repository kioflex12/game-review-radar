import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .selection import SourceError

_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_TIME = re.compile(r"(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})")
_AUDIO_EXTENSIONS = {"mp3": "MP3", "ogg": "OGG_OPUS", "wav": "WAV"}


def _seconds(value: str) -> float | None:
    match = _TIME.fullmatch(value)
    if not match:
        return None
    h, m, s, ms = match.groups()
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000


def parse_transcript(text: str, *, vtt: bool) -> list[dict]:
    if not vtt:
        words = text.split()
        return [
            {"start": None, "text": " ".join(words[index : index + 100])}
            for index in range(0, len(words), 100)
        ]
    result: list[dict] = []
    for block in re.split(r"\n[ \t]*\n", text.strip()):
        lines = block.splitlines()
        for index, line in enumerate(lines):
            if " --> " not in line:
                continue
            start = _seconds(line.split(" --> ", 1)[0].strip())
            cue = re.sub(r"<[^>]*>", "", " ".join(lines[index + 1 :]).strip())
            if start is not None and cue and (not result or result[-1]["text"] != cue):
                result.append({"start": start, "text": cue})
            break
    return result


class TranscriptInputs:
    def __init__(self, folder: str):
        self.folder = Path(folder)

    def transcript(self, video_id: str) -> list[dict] | None:
        if not _VIDEO_ID.fullmatch(video_id):
            raise SourceError("Invalid YouTube video ID", retryable=False)
        for extension in ("vtt", "txt"):
            path = self.folder / f"{video_id}.{extension}"
            if not path.is_file():
                continue
            if path.stat().st_size > 1_000_000:
                raise SourceError("Transcript file exceeds 1 MB", retryable=False)
            try:
                cues = parse_transcript(
                    path.read_text(encoding="utf-8-sig"), vtt=extension == "vtt"
                )
            except (OSError, UnicodeError):
                raise SourceError("Transcript file could not be read", retryable=False) from None
            if not cues:
                raise SourceError("Transcript file does not contain any speech", retryable=False)
            return cues
        return None

    def audio(self, video_id: str) -> tuple[str, str] | None:
        if not _VIDEO_ID.fullmatch(video_id):
            raise SourceError("Invalid YouTube video ID", retryable=False)
        path = self.folder / f"{video_id}.audio.json"
        if not path.is_file():
            return None
        try:
            if path.stat().st_size > 8000:
                raise ValueError
            metadata = json.loads(path.read_text(encoding="utf-8"))
            url = metadata["uri"]
            parsed = urlsplit(url)
            extension = parsed.path.rsplit(".", 1)[-1].lower()
            if (
                parsed.scheme != "https"
                or parsed.hostname != "storage.yandexcloud.net"
                or parsed.username
                or parsed.password
                or extension not in _AUDIO_EXTENSIONS
                or metadata.get("authorized") is not True
            ):
                raise ValueError
        except (ValueError, TypeError, AttributeError, KeyError, OSError):
            raise SourceError("Invalid authorized audio descriptor", retryable=False) from None
        return url, _AUDIO_EXTENSIONS[extension]


class SpeechKit:
    def __init__(self, api_key: str):
        self.http = httpx.Client(timeout=25, headers={"Authorization": f"Api-Key {api_key}"})

    def close(self) -> None:
        self.http.close()

    def _call(self, method: str, url: str, **kwargs) -> httpx.Response:
        try:
            response = self.http.request(method, url, **kwargs)
        except httpx.RequestError:
            raise SourceError("SpeechKit connection failed") from None
        if not response.is_success:
            code = response.status_code
            raise SourceError(
                f"SpeechKit responded with HTTP {code}", retryable=code == 429 or code >= 500
            )
        return response

    def start(self, uri: str, container: str) -> str:
        response = self._call(
            "POST",
            "https://stt.api.cloud.yandex.net/stt/v3/recognizeFileAsync",
            json={
                "uri": uri,
                "recognitionModel": {
                    "model": "general",
                    "audioFormat": {"containerAudio": {"containerAudioType": container}},
                },
            },
        )
        try:
            return str(response.json()["id"])
        except (ValueError, KeyError, TypeError):
            raise SourceError("SpeechKit returned no operation ID") from None

    def result(self, operation_id: str) -> list[dict] | None:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,120}", operation_id):
            raise SourceError("Invalid SpeechKit operation ID", retryable=False)
        status = self._call(
            "GET", f"https://operation.api.cloud.yandex.net/operations/{operation_id}"
        ).json()
        if not status.get("done"):
            return None
        if "error" in status:
            raise SourceError("SpeechKit rejected the provided audio", retryable=False)
        response = self._call(
            "GET",
            "https://stt.api.cloud.yandex.net/stt/v3/getRecognition",
            params={"operationId": operation_id},
        )
        try:
            return _speech_cues(response.text)
        except (ValueError, KeyError, TypeError):
            raise SourceError("SpeechKit returned an unreadable transcript") from None


def _speech_cues(jsonl: str) -> list[dict]:
    by_interval = {}
    for line in jsonl.splitlines():
        if not line.strip():
            continue
        result = json.loads(line).get("result", {})
        final = result.get("final") or result.get("finalRefinement", {}).get("normalizedText", {})
        for alternative in final.get("alternatives", [])[:1]:
            words = alternative.get("words", [])
            start = alternative.get("startTimeMs") or (
                words[0].get("startTimeMs", 0) if words else 0
            )
            end = alternative.get("endTimeMs") or (words[-1].get("endTimeMs", 0) if words else 0)
            if alternative.get("text", "").strip():
                by_interval[(int(start), int(end))] = {
                    "start": int(start) / 1000,
                    "text": alternative["text"],
                }
    return list(by_interval.values())
