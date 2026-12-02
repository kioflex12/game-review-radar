import os
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from game_review_radar.config import settings
from game_review_radar.db import Candidate, DayCursor, Enrichment, Game, Run, engine_for
from game_review_radar.domain import GameData, Rating, Review, SourcePage
from game_review_radar.queue import enqueue, prepare_run, retry_or_fail, save_game
from game_review_radar.selection import SourceError
from game_review_radar.web import app, score_band
from game_review_radar.worker import Worker
from game_review_radar.youtube import LetsPlay

pytestmark = pytest.mark.postgres
NOW = datetime(2024, 12, 1, 12, tzinfo=UTC)


@pytest.fixture
def sessions(monkeypatch):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL and apply Alembic migrations")
    if not (make_url(url).database or "").endswith("_test"):
        pytest.fail("Integration tests require a dedicated database ending in _test")
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("METACRITIC_ENABLED", "true")
    monkeypatch.setenv("OPERATOR_TOKEN", "local-test-token")
    settings.cache_clear()
    engine = engine_for(url)
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE games, day_cursors, runs, worker_state, youtube_quota CASCADE"))
    yield sessionmaker(bind=engine, expire_on_commit=False)
    settings.cache_clear()


class Source:
    @staticmethod
    def home():
        return SourcePage(tuple(f"game-{index}" for index in range(20)))

    @staticmethod
    def browse_page(page):
        assert page == 1
        return SourcePage(tuple(f"game-{index}" for index in range(65)))


def test_daily_batches_reserve_once_and_reset(sessions):
    with sessions.begin() as session:
        first, created = enqueue(session, NOW, scheduled=True)
        assert created
        same, duplicate = enqueue(session, NOW + timedelta(minutes=5), scheduled=True)
        assert not duplicate and same.id == first.id
    with sessions.begin() as session:
        prepare_run(session, first.id, NOW, NOW.date(), Source())
    with sessions.begin() as session:
        prepare_run(session, first.id, NOW, NOW.date(), Source())
        second, _ = enqueue(session, NOW + timedelta(hours=1), scheduled=True)
    with sessions.begin() as session:
        prepare_run(session, second.id, NOW, NOW.date(), Source())
        assert session.scalar(select(func.count()).select_from(Candidate)) == 40
        ids = list(session.scalars(select(Candidate.slug).where(Candidate.run_id == second.id)))
        assert ids == [f"game-{index}" for index in range(20, 40)]
        next_day = NOW + timedelta(days=1)
        third, _ = enqueue(session, next_day, scheduled=True)
        prepare_run(session, third.id, next_day, next_day.date(), Source())
        assert session.scalar(select(func.count()).select_from(Candidate)) == 60
        assert session.get(DayCursor, next_day.date()).home_done


def test_source_error_rolls_back_without_reserving_batch(sessions):
    class Broken(Source):
        @staticmethod
        def home():
            raise SourceError("changed layout")

    with sessions.begin() as session:
        run, _ = enqueue(session, NOW, scheduled=True)
    with pytest.raises(SourceError), sessions.begin() as session:
        prepare_run(session, run.id, NOW, NOW.date(), Broken())
    with sessions.begin() as session:
        assert session.get(Run, run.id).source is None
        assert session.get(DayCursor, NOW.date()) is None


def test_upsert_and_catalog_filters_use_the_selected_platform(sessions):
    with sessions.begin() as session:
        save_game(
            session,
            GameData(
                "alpha",
                "Alpha",
                "Puzzle adventure",
                genres=("Puzzle",),
                ratings=(Rating("pc", "PC", 71, 8.0), Rating("ps5", "PS5", 97, 8.9)),
            ),
            NOW,
            video=False,
        )
        save_game(
            session,
            GameData(
                "beta",
                "Beta",
                "Puzzle adventure",
                genres=("Puzzle",),
                ratings=(Rating("pc", "PC", 84, 9.0),),
            ),
            NOW,
            video=False,
        )
        save_game(
            session,
            GameData(
                "alpha",
                "Alpha",
                "Puzzle adventure",
                genres=("Puzzle",),
                ratings=(Rating("pc", "PC", 74, 8.0), Rating("ps5", "PS5", 97, 8.9)),
            ),
            NOW + timedelta(days=1),
            video=False,
        )

    with sessions.begin() as session:
        assert session.scalar(select(func.count()).select_from(Game)) == 2
        assert session.get(Enrichment, ("alpha", "critics")).revision == 2

    with TestClient(app) as client:
        assert client.get("/readyz").status_code == 200
        listing = client.get("/?platform=pc&sort=metascore_desc")
        assert listing.status_code == 200
        assert listing.text.index(">Beta</a>") < listing.text.index(">Alpha</a>")
        search = client.get("/?q=alpha")
        assert ">Alpha</a>" in search.text and ">Beta</a>" not in search.text
        card = client.get("/games/alpha")
        assert "Оценки по платформам" in card.text and "74" in card.text
        assert "Наивысшая оценка · PS5" in card.text
        assert "score-mixed" in card.text and "score-positive" in card.text
        results = client.get("/catalog/results?q=alpha")
        assert "Alpha" in results.text and "Beta" not in results.text
        assert "catalog-filters" not in results.text
        assert "/games/beta" in card.text
        assert client.get("/monitor").status_code == 200
        assert client.post("/api/runs").status_code == 403
        headers = {"X-Operator-Token": "local-test-token"}
        manual = client.post("/api/runs", headers=headers)
        repeat = client.post("/api/runs", headers=headers)
        assert manual.status_code == repeat.status_code == 202
        assert manual.json()["created"] and not repeat.json()["created"]
        payload = client.get("/api/status").json()
        assert payload["runs"][0]["id"] == manual.json()["run_id"]


def test_manual_concurrent_requests_create_one_run(sessions):
    def submit():
        with sessions.begin() as session:
            run, created = enqueue(session, NOW, scheduled=False)
            return run.id, created

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(lambda _: submit(), range(2)))
    assert first[0] == second[0]
    assert sum((first[1], second[1])) == 1


def test_worker_retries_a_game_and_resumes_persisted_batch(sessions):
    class FlakySource(Source):
        def __init__(self):
            self.failed_once = False

        def game(self, slug):
            if not self.failed_once:
                self.failed_once = True
                raise SourceError("temporary issue")
            return GameData(slug, slug, "Description", ratings=(Rating("pc", "PC", 82, 7.3),))

        def close(self):
            pass

    now = datetime.now(UTC)
    with sessions.begin() as session:
        run, _ = enqueue(session, now, scheduled=True)

    def simulate_worker():
        worker = Worker(sessions, settings())
        worker.source.close()
        worker.source = FlakySource()
        return worker

    first = simulate_worker()
    first.ingest(run)
    first.close()
    with sessions.begin() as session:
        rows = list(session.scalars(select(Candidate).order_by(Candidate.id)))
        assert len(rows) == 20
        assert rows[0].attempts == 1 and rows[0].status == "queued"
        rows[0].available_at = now - timedelta(seconds=1)
        persisted_run = session.get(Run, run.id)

    second = simulate_worker()
    second.source.failed_once = True
    second.ingest(persisted_run)
    second.close()
    with sessions.begin() as session:
        rows = list(session.scalars(select(Candidate).order_by(Candidate.id)))
        assert len(rows) == 20 and rows[0].status == "saved"
        assert session.get(Game, rows[0].slug) is not None
        assert session.get(Enrichment, (rows[0].slug, "players")).status == "queued"


@pytest.mark.browser
def test_chromium_catalog_and_manual_monitor(sessions):
    import uvicorn
    from playwright.sync_api import expect, sync_playwright

    with sessions.begin() as session:
        for slug, title in [("alpha", "Alpha"), ("beta", "Beta")]:
            save_game(
                session,
                GameData(
                    slug,
                    title,
                    "Puzzle adventure",
                    genres=("Puzzle",),
                    ratings=(Rating("pc", "PC", 80, 8.2),),
                ),
                NOW,
                video=False,
            )
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        with sync_playwright() as playwright:
            executable = os.environ.get("TEST_CHROME")
            browser = playwright.chromium.launch(executable_path=executable, headless=True)
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(url)
            page.get_by_role("searchbox", name="Название").fill("Alpha")
            page.get_by_label("Платформа").select_option("pc")
            expect(page.locator(".card h2")).to_have_count(1)
            expect(page.locator(".card h2")).to_have_text("Alpha")
            expect(page).to_have_url(re.compile(r"q=Alpha"))
            page.get_by_role("link", name="Сбросить").click()
            expect(page.locator(".card h2")).to_have_count(2)
            expect(page.get_by_role("searchbox", name="Название")).to_be_focused()
            expect(page).to_have_url(url + "/")
            page.get_by_role("heading", name="Alpha").get_by_role("link").click()
            expect(page.get_by_role("heading", name="Оценки по платформам")).to_be_visible()
            page.get_by_role("link", name="Beta", exact=True).click()
            expect(page.get_by_role("heading", name="Beta")).to_be_visible()
            page.get_by_role("link", name="Мониторинг").click()
            expect(page.get_by_text("Обновления подключены")).to_be_visible()
            page.get_by_label("Ключ оператора").fill("local-test-token")
            page.get_by_role("button", name="Запустить импорт").click()
            expect(page.get_by_text("поставлен в очередь", exact=False)).to_be_visible()
            expect(page.locator("#runs").get_by_text("В очереди", exact=True)).to_be_visible()
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=8)
        listener.close()


def test_review_failure_keeps_prior_result_and_other_audience_completes(sessions):
    with sessions.begin() as session:
        save_game(
            session,
            GameData("alpha", "Alpha", "Puzzle", ratings=(Rating("pc", "PC", 83, 8),)),
            NOW,
            video=False,
        )
        job = session.get(Enrichment, ("alpha", "critics"))
        job.result = {"count": 1, "conclusion": {"text": "Previous"}}

    class ReviewSource:
        @staticmethod
        def reviews(slug, kind, platforms):
            assert slug == "alpha" and platforms[0].platform == "pc"
            return [Review(kind, "https://example.test/review", "PC")], {
                "pc": 81 if kind == "critics" else 8.4,
            }

        @staticmethod
        def close():
            pass

    class Model:
        model = "test"

        @staticmethod
        def review_summary(rows, kind):
            assert rows[0].text == kind
            if kind == "critics":
                raise SourceError("temporary AI failure")
            return {"count": len(rows), "conclusion": {"text": "Player result"}}

        @staticmethod
        def close():
            pass

    worker = Worker(sessions, settings())
    worker.source.close()
    worker.source = ReviewSource()
    worker.ai = Model()
    worker.enrich()
    worker.enrich()
    worker.close()
    with sessions.begin() as session:
        critics = session.get(Enrichment, ("alpha", "critics"))
        players = session.get(Enrichment, ("alpha", "players"))
        assert critics.status == "queued" and critics.attempts == 1
        assert critics.result["conclusion"]["text"] == "Previous"
        assert critics.source_reviews[0]["text"] == "critics"
        assert players.status == "completed"
        assert players.result["conclusion"]["text"] == "Player result"
        game = session.get(Game, "alpha")
        assert game.ratings[0].metascore == 81 and game.ratings[0].userscore == 8.4
        save_game(
            session,
            GameData("alpha", "Alpha", "Puzzle", ratings=(Rating("pc", "PC", None, None),)),
            NOW,
            video=False,
        )
        assert game.ratings[0].metascore == 81 and game.ratings[0].userscore == 8.4


def test_video_reuses_selected_video_until_the_transcript_is_ready(sessions, tmp_path):
    with sessions.begin() as session:
        save_game(session, GameData("alpha", "Alpha", "Puzzle"), NOW, video=True)
        for job in session.scalars(select(Enrichment).where(Enrichment.kind != "video")):
            job.status = "empty"

    class YouTube:
        calls = 0

        def find_lets_play(self, title):
            assert title == "Alpha"
            self.calls += 1
            return LetsPlay("testvideo01", "Alpha walkthrough", 42)

    class Model:
        @staticmethod
        def video_summary(cues, *, game_title):
            assert cues == [{"text": "I enjoyed the puzzles.", "start": None}]
            return {"conclusion": "Понравились головоломки", "highlights": []}

        @staticmethod
        def close():
            pass

    worker = Worker(sessions, settings())
    worker.transcripts.folder = tmp_path
    youtube = YouTube()
    worker.youtube = youtube
    worker.ai = Model()
    worker.enrich()
    with sessions.begin() as session:
        job = session.get(Enrichment, ("alpha", "video"))
        assert job.status == "awaiting_transcript"
        assert job.result["video_id"] == "testvideo01"
        job.available_at = NOW
    (tmp_path / "testvideo01.txt").write_text("I enjoyed the puzzles.", encoding="utf-8")
    worker.enrich()
    worker.close()
    with sessions.begin() as session:
        job = session.get(Enrichment, ("alpha", "video"))
        assert job.status == "completed" and youtube.calls == 1
        assert job.result["summary"]["conclusion"] == "Понравились головоломки"


def test_supadata_polls_same_video_and_keeps_late_speech(sessions, monkeypatch, tmp_path):
    video_id = "testvideo01"
    monkeypatch.setenv("SUPADATA_VIDEO_IDS", video_id)
    monkeypatch.setenv("SUPADATA_API_KEY", "fixture-key")
    monkeypatch.setenv("TRANSCRIPTS_DIR", str(tmp_path))
    settings.cache_clear()
    with sessions.begin() as session:
        save_game(session, GameData("alpha", "Alpha", "Puzzle"), NOW, video=True)
        for job in session.scalars(select(Enrichment).where(Enrichment.kind != "video")):
            job.status = "empty"

    calls = []

    def provider(request):
        calls.append(request)
        if request.url.path == "/v1/transcript":
            assert request.url.params["url"] == f"https://www.youtube.com/watch?v={video_id}"
            assert request.url.params["mode"] == "auto"
            return httpx.Response(202, json={"jobId": "provider-job"})
        assert request.url.path == "/v1/transcript/provider-job"
        if len(calls) == 2:
            return httpx.Response(200, json={"status": "active"})
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "result": {
                    "content": [
                        {"text": "Late speech", "offset": 500_000, "duration": 2000},
                        {"text": "I enjoyed the puzzles.", "offset": 2500, "duration": 2000},
                    ]
                },
            },
        )

    class YouTube:
        @staticmethod
        def find_lets_play(title):
            assert title == "Alpha"
            return LetsPlay(video_id, "Alpha walkthrough", 42)

    class Model:
        @staticmethod
        def video_summary(cues, *, game_title):
            assert cues == [
                {"text": "I enjoyed the puzzles.", "start": 2.5, "end": 4.5},
                {"text": "Late speech", "start": 500.0, "end": 502.0},
            ]
            assert game_title == "Alpha"
            return {"conclusion": "Автору понравились головоломки.", "opinion_version": 4}

        @staticmethod
        def close():
            pass

    for expected in ("awaiting_transcript", "awaiting_transcript", "completed"):
        worker = Worker(sessions, settings())
        worker.youtube = YouTube()
        worker.ai = Model()
        worker.supadata.http.close()
        worker.supadata.http = httpx.Client(transport=httpx.MockTransport(provider))
        try:
            worker.enrich()
        finally:
            worker.close()
        with sessions.begin() as session:
            job = session.get(Enrichment, ("alpha", "video"))
            assert job.status == expected and job.result["supadata_job"] == "provider-job"
            job.available_at = NOW

    assert len(calls) == 3
    with sessions.begin() as session:
        saved = session.get(Enrichment, ("alpha", "video")).result["video_transcript"]
        assert saved["video_id"] == video_id and saved["cues"][-1]["start"] == 500.0
    with TestClient(app) as client:
        card = client.get("/games/alpha")
        assert "Мнение автора летсплея" in card.text
        assert f"https://www.youtube.com/watch?v={video_id}" in card.text
        assert "&amp;t=" not in card.text
        assert "Головоломки</li>" not in card.text
        assert "Автору понравились головоломки." in card.text


def test_review_worker_uses_the_captured_reviews_before_video(sessions):
    critic = Review("Puzzles are varied", "https://example.test/critic", "PC")
    with sessions.begin() as session:
        save_game(
            session,
            GameData("alpha", "Alpha", "Puzzle", critic_reviews=(critic,), player_reviews=()),
            NOW,
            video=True,
        )
        session.get(Enrichment, ("alpha", "video")).available_at = NOW - timedelta(seconds=1)

    class Model:
        model = "test"

        def review_summary(self, reviews, kind):
            assert kind == "critics"
            assert reviews == [critic]
            return {"count": 1}

        def close(self):
            pass

    worker = Worker(sessions, settings())
    worker.ai = Model()

    def unexpected_fetch(*args):
        pytest.fail("The review worker redownloaded data already fetched by ingestion")

    worker.source.reviews = unexpected_fetch
    try:
        worker.enrich(video=False)
        worker.enrich(video=False)
    finally:
        worker.close()
    with sessions.begin() as session:
        assert session.get(Enrichment, ("alpha", "critics")).status == "completed"
        assert session.get(Enrichment, ("alpha", "players")).status == "empty"
        assert session.get(Enrichment, ("alpha", "video")).status == "queued"

@pytest.mark.parametrize(
    ("score", "scale", "band"),
    [(None, 100, "missing"), (49, 100, "negative"), (50, 100, "mixed"),
     (74, 100, "mixed"), (75, 100, "positive"), (7.4, 10, "mixed"), (7.5, 10, "positive")],
)
def test_score_color_boundaries(score, scale, band):
    assert score_band(score, scale) == band

def test_initial_import_retries_a_transient_source_failure_past_three_attempts(sessions):
    with sessions.begin() as session:
        run, _ = enqueue(session, NOW, scheduled=True)
        for _ in range(3):
            retry_or_fail(run, NOW, SourceError("Connection timed out"))
        assert run.status == "queued" and run.available_at > NOW
        assert run.source is None and run.finished_at is None
        for _ in range(3):
            retry_or_fail(run, NOW, SourceError("Connection timed out"))
        assert run.status == "failed" and run.finished_at == NOW
