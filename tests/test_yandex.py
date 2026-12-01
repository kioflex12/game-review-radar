import httpx
import pytest

from game_review_radar.domain import Review
from game_review_radar.selection import SourceError
from game_review_radar.transcripts import _speech_cues, parse_transcript
from game_review_radar.yandex import AiStudio, ReviewSummary, evidence_is_valid, fingerprint


def summary(evidence):
    return {
        "conclusion": {"text": "Interesting puzzles", "evidence": evidence},
        "positive": [{"text": "Puzzles", "evidence": [1]}],
        "negative": [],
    }


def test_yandex_summary_keeps_source_links_and_checks_evidence(monkeypatch):
    ai = AiStudio("test-folder", "not-a-live-key", "example")
    import json

    def respond(url, *, json: dict):
        assert json["messages"][0]["role"] == "system"
        assert json["jsonSchema"]["schema"]["type"] == "object"
        return response

    response = httpx.Response(
        200,
        json={
            "result": {
                "modelVersion": "unit-test",
                "alternatives": [{"message": {"text": json.dumps(summary([1]))}}],
            }
        },
    )
    monkeypatch.setattr(ai.http, "post", respond)
    result = ai.review_summary(
        [Review("Interesting puzzles", "https://example.test/review", "PC")], "critics"
    )
    assert result["count"] == 1
    assert result["references"][0]["url"] == "https://example.test/review"
    assert result["model_version"] == "unit-test"
    response = httpx.Response(
        200,
        json={
            "result": {
                "alternatives": [{"message": {"text": json.dumps(summary([2]))}}],
            }
        },
    )
    with pytest.raises(SourceError, match="outside"):
        ai.review_summary(
            [Review("Interesting puzzles", "https://example.test/review", "PC")], "critics"
        )
    ai.close()


def test_fingerprint_changes_with_prompt_inputs_and_audience():
    assert fingerprint("model", "critics", [1]) == fingerprint("model", "critics", [1])
    assert fingerprint("model", "critics", [1]) != fingerprint("model", "players", [1])
    assert not evidence_is_valid(ReviewSummary.model_validate(summary([3])), 1)


def test_timed_transcript_and_speechkit_results_preserve_timestamp():
    cues = parse_transcript(
        "WEBVTT\n\n00:01.500 --> 00:03.900\n<i>First scene</i>\n\n"
        "00:04.000 --> 00:09.000\nSecond scene\n",
        vtt=True,
    )
    assert cues == [{"start": 1.5, "text": "First scene"}, {"start": 4.0, "text": "Second scene"}]
    assert _speech_cues(
        '{"result":{"final":{"alternatives":[{"startTimeMs":"1500","endTimeMs":"2000","text":"Speech"}]}}}'
    ) == [{"start": 1.5, "text": "Speech"}]
