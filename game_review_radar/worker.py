import argparse
import logging
from dataclasses import asdict
from datetime import UTC, datetime, time, timedelta
from time import sleep
from zoneinfo import ZoneInfo

from sqlalchemy import text, update
from sqlalchemy.orm import sessionmaker

from .config import Settings, settings
from .db import Candidate, Enrichment, Game, PlatformScore, Run, YouTubeQuota, engine_for
from .domain import Rating, Review
from .metacritic import Metacritic
from .queue import (
    ENRICHMENT_LOCK,
    VIDEO_LOCK,
    WORKER_LOCK,
    enqueue,
    finish_run,
    heartbeat,
    next_candidate,
    next_enrichment,
    next_run,
    prepare_run,
    retry_or_fail,
    save_game,
)
from .selection import SourceError
from .supadata import Supadata, SupadataQuota, UncertainSubmission
from .transcripts import SpeechKit, TranscriptInputs
from .yandex import VIDEO_OPINION_VERSION, AiStudio, fingerprint, publishable_opinion
from .youtube import YouTubeApiError, YouTubeClient

LOGGER = logging.getLogger(__name__)
PACIFIC = ZoneInfo("America/Los_Angeles")


def _now() -> datetime:
    return datetime.now(UTC)


def _quota_reset(now: datetime) -> datetime:
    tomorrow = now.astimezone(PACIFIC).date() + timedelta(days=1)
    return datetime.combine(tomorrow, time(), PACIFIC).astimezone(UTC)


class DailyQuota(RuntimeError):
    pass


class Worker:
    def __init__(self, sessions: sessionmaker, config: Settings):
        self.sessions = sessions
        self.config = config
        self.source = Metacritic()
        self.ai = (
            AiStudio(config.yandex_folder, config.yandex_api_key, config.yandex_model)
            if config.yandex_folder and config.yandex_api_key
            else None
        )
        self.speech = SpeechKit(config.yandex_api_key) if config.yandex_api_key else None
        self.transcripts = TranscriptInputs(config.transcripts_dir)
        self.supadata = Supadata(config.supadata_api_key) if config.supadata_api_key else None
        self.youtube = (
            YouTubeClient(config.youtube_api_key, before_search=self.reserve_youtube_search)
            if config.youtube_api_key
            else None
        )

    def close(self) -> None:
        self.source.close()
        if self.ai:
            self.ai.close()
        if self.speech:
            self.speech.close()
        if self.supadata:
            self.supadata.close()

    def reserve_youtube_search(self) -> None:
        day = _now().astimezone(PACIFIC).date()
        with self.sessions.begin() as session:
            quota = session.get(YouTubeQuota, day)
            if quota is None:
                quota = YouTubeQuota(day=day, searches=0)
                session.add(quota)
            if quota.searches >= self.config.youtube_search_quota:
                raise DailyQuota
            quota.searches += 1

    def tick(self, *, role: str = "all") -> None:
        now = _now()
        if not self.config.metacritic_enabled:
            with self.sessions.begin() as session:
                heartbeat(
                    session,
                    now,
                    "Ожидает подключения Metacritic",
                    worker_id={"enrichment": 2, "video": 3}.get(role, 1),
                )
            return
        if role in ("enrichment", "video"):
            self.enrich(video=role == "video")
            return

        local_now = now.astimezone(self.config.timezone)
        start_of_day = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        with self.sessions.begin() as session:
            session.execute(
                update(Run)
                .where(Run.status == "queued", Run.source.is_(None), Run.created_at < start_of_day)
                .values(
                    status="failed", finished_at=now, error="День обработки завершён до запуска."
                )
            )
            enqueue(session, local_now, scheduled=True)
            run = next_run(session, now)
            heartbeat(session, now, f"Обход #{run.id}" if run else "Ожидает задачи")
        if run:
            self.ingest(run)
        if role == "all":
            self.enrich()

    def ingest(self, run: Run) -> None:
        now = _now()
        if run.source is None:
            try:
                with self.sessions.begin() as session:
                    prepare_run(
                        session,
                        run.id,
                        now,
                        now.astimezone(self.config.timezone).date(),
                        self.source,
                    )
            except SourceError as error:
                with self.sessions.begin() as session:
                    current = session.get(Run, run.id)
                    if current is not None:
                        retry_or_fail(current, _now(), error)
                return

        with self.sessions.begin() as session:
            candidate = next_candidate(session, run.id, now)
            if candidate is None:
                finish_run(session, run.id, _now())
                return

        try:
            data = self.source.game(candidate.slug)
        except SourceError as error:
            with self.sessions.begin() as session:
                item = session.get(Candidate, candidate.id)
                if item is not None:
                    retry_or_fail(item, _now(), error)
                finish_run(session, run.id, _now())
            return

        with self.sessions.begin() as session:
            item = session.get(Candidate, candidate.id)
            if item is None:
                return
            save_game(session, data, _now(), video=self.config.video_discovery_enabled)
            item.status = "saved"
            item.error = None
            session.flush()
            finish_run(session, run.id, _now())

    def enrich(self, *, video: bool | None = None) -> None:
        now = _now()
        worker_id = 3 if video else 2
        with self.sessions.begin() as session:
            job = next_enrichment(session, now, video=video)
            if job is None:
                heartbeat(session, now, "Ожидает задачи", worker_id=worker_id)
                return
            heartbeat(session, now, f"{job.kind}: {job.slug}", worker_id=worker_id)

        try:
            if job.kind == "video":
                self.video(job)
            else:
                self.reviews(job)
        except DailyQuota:
            self.update_job(
                job, "deferred", error="Исчерпан дневной лимит поиска.", at=_quota_reset(now)
            )
        except YouTubeApiError as error:
            if error.reason in {"quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"}:
                self.update_job(job, "deferred", error=str(error), at=_quota_reset(now))
            else:
                self.fail_job(
                    job,
                    SourceError(
                        str(error),
                        retryable=error.status is None
                        or error.status == 429
                        or error.status >= 500,
                    ),
                )
        except SupadataQuota as error:
            self.update_job(job, "deferred", error=str(error), at=_now() + timedelta(hours=2))
        except SourceError as error:
            self.fail_job(job, error)

    def update_job(
        self,
        job: Enrichment,
        status: str,
        *,
        result: dict | None = None,
        input_hash: str | None = None,
        at: datetime | None = None,
        error: str | None = None,
    ) -> bool:
        with self.sessions.begin() as session:
            row = session.get(Enrichment, (job.slug, job.kind), with_for_update=True)
            if row is None or row.revision != job.revision:
                return False
            row.status = status
            row.available_at = at or _now()
            row.error = error
            if result is not None:
                row.result = result
                row.updated_at = _now()
            if input_hash is not None:
                row.input_hash = input_hash
        return True

    def fail_job(self, job: Enrichment, error: SourceError) -> None:
        with self.sessions.begin() as session:
            row = session.get(Enrichment, (job.slug, job.kind), with_for_update=True)
            if row is not None and row.revision == job.revision:
                retry_or_fail(row, _now(), error)

    def reviews(self, job: Enrichment) -> None:
        if job.source_reviews is not None:
            rows = [Review(**row) for row in job.source_reviews]
        else:
            with self.sessions.begin() as session:
                game = session.get(Game, job.slug)
                if game is None:
                    return
                platforms = [
                    Rating(row.platform, row.label, row.metascore, row.userscore)
                    for row in game.ratings
                ]
            rows, scores = self.source.reviews(job.slug, job.kind, platforms)
            with self.sessions.begin() as session:
                current = session.get(Enrichment, (job.slug, job.kind), with_for_update=True)
                if current is None or current.revision != job.revision:
                    return
                for platform, score in scores.items():
                    rating = session.get(PlatformScore, (job.slug, platform))
                    if rating is not None:
                        if job.kind == "critics":
                            rating.metascore = int(score) if score is not None else None
                        else:
                            rating.userscore = score
                current.source_reviews = [asdict(row) for row in rows]
        if self.ai is None:
            self.update_job(
                job, "deferred", error="AI Studio не настроен.", at=_now() + timedelta(minutes=15)
            )
            return
        digest = fingerprint(self.ai.model, job.kind, [asdict(row) for row in rows])
        if job.input_hash == digest and job.result is not None:
            self.update_job(job, "completed" if rows else "empty")
            return
        if not rows:
            self.update_job(job, "empty", result={"count": 0}, input_hash=digest)
            return
        self.update_job(
            job, "completed", result=self.ai.review_summary(rows, job.kind), input_hash=digest
        )

    def video(self, job: Enrichment) -> None:
        if self.youtube is None:
            self.update_job(
                job, "deferred", error="YouTube API не настроен.", at=_now() + timedelta(minutes=15)
            )
            return
        result = dict(job.result or {})
        summary = result.get("summary") or {}
        conclusion = summary.get("conclusion")
        current_opinion = summary.get("opinion_version") == VIDEO_OPINION_VERSION and (
            conclusion is None or publishable_opinion(conclusion)
        )
        if current_opinion and job.updated_at and _now() - job.updated_at < timedelta(days=7):
            self.update_job(job, "completed")
            return
        previous = result
        if current_opinion:
            result = {}
        with self.sessions.begin() as session:
            game = session.get(Game, job.slug)
            if game is None:
                return
            title = game.title
        if "video_id" not in result:
            selected = self.youtube.find_lets_play(title)
            if selected is None:
                self.update_job(job, "empty", result={"searched_at": _now().isoformat()})
                return
            result = {**asdict(selected), "url": selected.url, "searched_at": _now().isoformat()}
            if current_opinion and selected.video_id == previous["video_id"]:
                self.update_job(job, "completed", result={**previous, **result})
                return
            # Persist the selected video before seeking its transcript or calling the model.
            self.update_job(job, "queued", result=result)
        if self.ai is None:
            self.update_job(
                job,
                "deferred",
                result=result,
                error="AI Studio не настроен.",
                at=_now() + timedelta(minutes=15),
            )
            return
        video_id = result["video_id"]
        stored = result.get("video_transcript") or {}
        cues = stored.get("cues") if stored.get("video_id") == video_id else None
        if cues is None:
            cues = self.transcripts.transcript(video_id)
        if cues is None and self.speech is not None:
            if "speech_operation" in result:
                cues = self.speech.result(result["speech_operation"])
            else:
                audio = self.transcripts.audio(video_id)
                if audio:
                    result["speech_operation"] = self.speech.start(*audio)
            if "speech_operation" in result and cues is None:
                self.update_job(
                    job, "awaiting_transcript", result=result, at=_now() + timedelta(seconds=45)
                )
                return
        native_missing = result.get("supadata_mode") == "native" and result.get("supadata_cues") == []
        can_generate = self.config.supadata_auto_enabled or video_id in self.config.supadata_video_ids
        mode = "auto" if can_generate and (
            native_missing or result.get("supadata_mode") == "auto"
            or not self.config.supadata_native_enabled
            or video_id in self.config.supadata_video_ids
        ) else "native"
        if cues is None and self.supadata and (mode == "auto" or self.config.supadata_native_enabled):
            cues = self.supadata_transcript(job, result, self.supadata, mode=mode)
            if cues is None:
                return
            if not cues:
                if mode == "native" and can_generate:
                    result["supadata_cues"] = []
                    self.update_job(
                        job,
                        "awaiting_transcript",
                        result=result,
                        at=_now() + timedelta(minutes=5),
                        error="Субтитров нет. Запланировано распознавание речи.",
                    )
                    return
                self.update_job(
                    job,
                    "empty",
                    result=result,
                    error=(
                        "У выбранного ролика нет доступных субтитров."
                        if mode == "native"
                        else "Нет доступной расшифровки речи автора."
                    ),
                )
                return
        if not cues:
            self.update_job(
                job,
                "awaiting_transcript",
                result=result,
                at=_now() + timedelta(minutes=15),
                error="Нет доступной расшифровки выбранного ролика.",
            )
            return
        result.pop("transcript_excerpt", None)
        result["video_transcript"] = {"video_id": video_id, "cues": cues}
        result.pop("speech_operation", None)
        result.pop("supadata_cues", None)
        result.pop("supadata_submitting", None)
        if not stored and not self.update_job(job, "queued", result=result):
            return
        result["summary"] = self.ai.video_summary(cues, game_title=title)
        self.update_job(job, "completed", result=result)

    def supadata_transcript(
        self, job: Enrichment, result: dict, client: Supadata, *, mode: str
    ) -> list[dict] | None:
        if mode == "auto" and result.get("supadata_mode") == "native" and result.get("supadata_cues") == []:
            result.pop("supadata_cues")
            result.pop("supadata_job", None)
        if "supadata_cues" in result:
            return result["supadata_cues"]
        if "supadata_job" in result:
            cues = client.result(result["supadata_job"])
            if cues is None:
                self.update_job(
                    job, "awaiting_transcript", result=result, at=_now() + timedelta(seconds=45)
                )
            return cues
        if result.get("supadata_submitting"):
            raise SourceError(
                "Проверьте отправленный запрос в Supadata. Повтор может списать кредиты.",
                retryable=False,
            )
        result["supadata_submitting"] = True
        result["supadata_mode"] = mode
        if not self.update_job(job, "awaiting_transcript", result=result):
            return None
        try:
            received = client.start(result["video_id"], mode=mode)
        except UncertainSubmission as error:
            raise SourceError(str(error), retryable=False) from None
        except SourceError:
            result.pop("supadata_submitting")
            self.update_job(job, "queued", result=result)
            raise
        result.pop("supadata_submitting")
        if isinstance(received, str):
            result["supadata_job"] = received
            self.update_job(
                job, "awaiting_transcript", result=result, at=_now() + timedelta(seconds=45)
            )
            return None
        result["supadata_cues"] = received
        self.update_job(job, "queued", result=result)
        return received


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--role", choices=("ingestion", "enrichment", "video"), default="ingestion")
    role = parser.parse_args().role
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = settings()
    engine = engine_for(config.database_url)
    try:
        # Keep the transaction sessions bound to the connection holding the advisory lock.
        with engine.connect() as connection:
            owned = connection.scalar(
                text("SELECT pg_try_advisory_lock(:lock)"),
                {"lock": {"enrichment": ENRICHMENT_LOCK, "video": VIDEO_LOCK}.get(role, WORKER_LOCK)},
            )
            connection.commit()
            if not owned:
                LOGGER.info("Another worker owns ingestion; waiting for supervisor restart.")
                sleep(15)
                return
            worker = Worker(sessionmaker(bind=connection, expire_on_commit=False), config)
            try:
                while True:
                    worker.tick(role=role)
                    sleep(2)
            finally:
                worker.close()
    except KeyboardInterrupt:
        return
    finally:
        # A session advisory lock is released when the physical connection closes.
        engine.dispose()


if __name__ == "__main__":
    main()
