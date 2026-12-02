"""Fetch timestamped speech from approved YouTube videos."""

import re
from math import isfinite

import httpx

from .selection import SourceError

_ENDPOINT = "https://api.supadata.ai/v1/transcript"
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,120}")


class UncertainSubmission(SourceError):
    """The provider may have accepted the request and counted it against the quota."""


class SupadataQuota(SourceError):
    """The provider has temporarily rejected requests for this account."""


class Supadata:
    def __init__(self, api_key: str):
        self.http = httpx.Client(timeout=110, headers={"x-api-key": api_key})

    def close(self) -> None:
        self.http.close()

    def _get(self, url: str, *, submit: bool = False, **kwargs) -> tuple[int, dict]:
        try:
            response = self.http.get(url, **kwargs)
        except httpx.RequestError:
            if submit:
                raise UncertainSubmission("Supadata не подтвердила приём запроса.") from None
            raise SourceError("Не удалось получить статус Supadata.") from None
        status = response.status_code
        if status == 206:
            return status, {}
        if status == 429:
            raise SupadataQuota("Supadata ограничила запросы на расшифровку.")
        if status not in (200, 202):
            message = (
                "Бесплатные кредиты Supadata закончились."
                if status in (402, 403)
                else f"Supadata вернула HTTP {status}."
            )
            raise SourceError(message, retryable=status == 429 or status >= 500)
        try:
            data = response.json()
            if isinstance(data, dict):
                return status, data
        except ValueError:
            pass
        error_class = UncertainSubmission if submit else SourceError
        raise error_class("Supadata вернула некорректный ответ.")

    def start(self, video_id: str, *, mode: str = "auto") -> str | list[dict]:
        if not _VIDEO_ID.fullmatch(video_id):
            raise SourceError("Некорректный ID ролика YouTube.", retryable=False)
        status, data = self._get(
            _ENDPOINT,
            submit=True,
            params={
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "mode": mode,
                "text": "false",
            },
        )
        if status == 206:
            return []
        if status == 202:
            job_id = data.get("jobId")
            if isinstance(job_id, str) and _JOB_ID.fullmatch(job_id):
                return job_id
            raise UncertainSubmission("Supadata не вернула ID принятого запроса.")
        try:
            return _transcript(data)
        except SourceError as error:
            raise UncertainSubmission(str(error)) from None

    def result(self, job_id: str) -> list[dict] | None:
        if not _JOB_ID.fullmatch(job_id):
            raise SourceError("Некорректный ID задачи Supadata.", retryable=False)
        _, data = self._get(f"{_ENDPOINT}/{job_id}", timeout=20)
        status = data.get("status")
        if status in ("queued", "active"):
            return None
        if status == "failed":
            raise SourceError("Supadata не смогла распознать речь.", retryable=False)
        if status != "completed":
            raise SourceError("Supadata вернула неизвестный статус.")
        return _transcript(data.get("result"))


def _transcript(data: object) -> list[dict]:
    if not isinstance(data, dict) or not isinstance(data.get("content"), list):
        raise SourceError("Supadata не вернула фрагменты речи с таймкодами.")
    cues = []
    try:
        for chunk in data["content"]:
            text = chunk["text"].strip()
            offset = float(chunk["offset"])
            end = offset + float(chunk["duration"])
            if text and isfinite(offset) and isfinite(end) and 0 <= offset < end:
                cues.append({"start": offset / 1000, "end": end / 1000, "text": text})
    except (ValueError, KeyError, TypeError, OverflowError, AttributeError):
        raise SourceError("Supadata вернула некорректные фрагменты речи.") from None
    return sorted(cues, key=lambda cue: cue["start"])
