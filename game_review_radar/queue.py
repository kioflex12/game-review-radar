from dataclasses import asdict
from datetime import datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from .db import Candidate, DayCursor, Enrichment, Game, PlatformScore, Run, WorkerState
from .domain import DailySelection, GameData
from .selection import BATCH_SIZE, SourceError, select_batch

ENQUEUE_LOCK = 7811501
WORKER_LOCK = 7811502
ENRICHMENT_LOCK = 7811503
VIDEO_LOCK = 7811504
ACTIVE_RUNS = ("queued", "running")
MAX_ATTEMPTS = 3
CARD_IMPORT_ATTEMPTS = 5
IMPORT_START_ATTEMPTS = 6


def enqueue(session: Session, now: datetime, *, scheduled: bool) -> tuple[Run, bool]:
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": ENQUEUE_LOCK})
    slot = now.replace(minute=0, second=0, microsecond=0) if scheduled else None
    if scheduled:
        existing = session.scalar(select(Run).where(Run.slot == slot))
    else:
        existing = session.scalar(
            select(Run).where(Run.status.in_(ACTIVE_RUNS)).order_by(Run.id).limit(1)
        )
    if existing is not None:
        return existing, False
    run = Run(slot=slot, created_at=now, available_at=now)
    session.add(run)
    session.flush()
    return run, True


def heartbeat(session: Session, now: datetime, activity: str, *, worker_id: int = 1) -> None:
    state = session.get(WorkerState, worker_id)
    if state is None:
        session.add(WorkerState(id=worker_id, heartbeat=now, activity=activity))
    else:
        state.heartbeat = now
        state.activity = activity


def next_run(session: Session, now: datetime) -> Run | None:
    run = session.scalar(select(Run).where(Run.status.in_(ACTIVE_RUNS)).order_by(Run.id).limit(1))
    return run if run and run.available_at <= now else None


def prepare_run(session: Session, run_id: int, now: datetime, day, source) -> None:
    run = session.get(Run, run_id)
    if run is None or run.source is not None:
        return
    row = session.get(DayCursor, day)
    cursor = (
        DailySelection(row.home_done, row.next_page, row.buffer, row.exhausted)
        if row is not None
        else DailySelection()
    )
    seen = set(session.scalars(select(Candidate.slug).where(Candidate.day == day)))
    label, slugs, updated = select_batch(cursor, seen, source.home, source.browse_page)
    if row is None:
        row = DayCursor(day=day)
        session.add(row)
    row.home_done = updated.home_done
    row.next_page = updated.next_page
    row.buffer = updated.buffer
    row.exhausted = updated.exhausted
    run.source = label
    run.day = day
    run.status = "running"
    run.started_at = run.started_at or now
    run.error = (
        f"В источнике найдено только {len(slugs)} из {BATCH_SIZE} новых игр."
        if len(slugs) < BATCH_SIZE
        else None
    )
    session.add_all(
        Candidate(run_id=run.id, day=day, slug=slug, available_at=now) for slug in slugs
    )


def next_candidate(session: Session, run_id: int, now: datetime) -> Candidate | None:
    return session.scalar(
        select(Candidate)
        .where(
            Candidate.run_id == run_id,
            Candidate.status == "queued",
            Candidate.available_at <= now,
        )
        .order_by(Candidate.id)
        .limit(1)
    )


def retry_or_fail(item: Candidate | Enrichment | Run, now: datetime, error: SourceError) -> None:
    item.attempts += 1
    item.error = str(error)
    starting_import = isinstance(item, Run) and item.source is None
    limit = MAX_ATTEMPTS
    if starting_import:
        limit = IMPORT_START_ATTEMPTS
    elif isinstance(item, Candidate):
        limit = CARD_IMPORT_ATTEMPTS
    if error.retryable and item.attempts < limit:
        delay = error.retry_after if error.retry_after is not None else 10 * (2**item.attempts)
        item.status = "queued"
        item.available_at = now + timedelta(seconds=max(1, delay))
    else:
        item.status = "failed"
        if isinstance(item, Run):
            item.finished_at = now


def finish_run(session: Session, run_id: int, now: datetime) -> None:
    run = session.get(Run, run_id)
    if run is None or run.source is None:
        return
    statuses = set(session.scalars(select(Candidate.status).where(Candidate.run_id == run_id)))
    if "queued" in statuses:
        return
    run.status = "partial" if run.error or "failed" in statuses else "completed"
    run.finished_at = now


def save_game(session: Session, data: GameData, now: datetime, *, video: bool) -> None:
    kinds = ("critics", "players", "video") if video else ("critics", "players")
    jobs = {kind: session.get(Enrichment, (data.slug, kind), with_for_update=True) for kind in kinds}
    game = session.get(Game, data.slug)
    if game is None:
        game = Game(slug=data.slug)
        session.add(game)
    game.title = data.title
    game.description = data.description
    game.cover = data.cover
    game.video = data.video
    game.developers = list(data.developers)
    game.genres = list(data.genres)
    game.refreshed_at = now
    current = {row.platform: row for row in game.ratings}
    fetched = {rating.platform for rating in data.ratings}
    for platform, old_score in current.items():
        if platform not in fetched:
            game.ratings.remove(old_score)
    for rating in data.ratings:
        row = current.get(rating.platform)
        if row is None:
            row = PlatformScore(platform=rating.platform)
            game.ratings.append(row)
        row.label = rating.label
        if rating.metascore is not None or data.critic_reviews is not None:
            row.metascore = rating.metascore
        if rating.userscore is not None or data.player_reviews is not None:
            row.userscore = rating.userscore
    session.flush()
    samples = {"critics": data.critic_reviews, "players": data.player_reviews}
    for kind, job in jobs.items():
        if job is None:
            job = Enrichment(slug=data.slug, kind=kind, revision=0)
            session.add(job)
        if kind in samples:
            sample = samples[kind]
            job.source_reviews = [asdict(review) for review in sample] if sample is not None else None
        if kind == "video" and job.status in ("awaiting_transcript", "deferred"):
            continue
        job.revision += 1
        job.status = "queued"
        job.available_at = now
        job.attempts = 0
        job.error = None


def next_enrichment(
    session: Session, now: datetime, *, video: bool | None = None
) -> Enrichment | None:
    pending = select(Enrichment).where(
        Enrichment.status.in_(("queued", "deferred", "awaiting_transcript")),
        Enrichment.available_at <= now,
    )
    if video is not None:
        pending = pending.where(Enrichment.kind == "video" if video else Enrichment.kind != "video")
    return session.scalar(
        pending.order_by(Enrichment.available_at, Enrichment.slug, Enrichment.kind).limit(1)
    )


def run_snapshot(session: Session, limit: int = 12) -> dict:
    runs = list(session.scalars(select(Run).order_by(Run.id.desc()).limit(limit)))
    counts: dict[int, dict[str, int]] = {}
    if runs:
        result = session.execute(
            select(Candidate.run_id, Candidate.status, func.count())
            .where(Candidate.run_id.in_([run.id for run in runs]))
            .group_by(Candidate.run_id, Candidate.status)
        )
        for run_id, status, count in result:
            counts.setdefault(run_id, {})[status] = count
    states = list(session.scalars(select(WorkerState).order_by(WorkerState.id)))
    enrichment: dict[str, int] = {}
    by_kind: dict[str, dict[str, int]] = {}
    holds: dict[tuple[str, str, str], tuple[int, datetime]] = {}
    groups = session.execute(
        select(
            Enrichment.kind,
            Enrichment.status,
            Enrichment.error,
            func.count(),
            func.min(Enrichment.available_at),
        ).group_by(Enrichment.kind, Enrichment.status, Enrichment.error)
    )
    for kind, status, error, count, available in groups:
        enrichment[status] = enrichment.get(status, 0) + count
        kinds = by_kind.setdefault(kind, {})
        kinds[status] = kinds.get(status, 0) + count
        if status in {"deferred", "awaiting_transcript"}:
            holds[(kind, status, error or "")] = (count, available)
    return {
        "workers": [
            {
                "name": {1: "Импорт", 2: "Отзывы", 3: "Видео"}.get(state.id, "Воркер"),
                "heartbeat": state.heartbeat.isoformat(),
                "activity": state.activity,
            }
            for state in states
        ],
        "runs": [
            {
                "id": run.id,
                "time": run.created_at.isoformat(),
                "trigger": "scheduled" if run.slot is not None else "manual",
                "status": run.status,
                "source": run.source,
                "error": run.error,
                "attempts": run.attempts,
                "retry_at": run.available_at.isoformat()
                if run.status == "queued" and run.attempts
                else None,
                "counts": counts.get(run.id, {}),
            }
            for run in runs
        ],
        "enrichment": enrichment,
        "enrichment_by_kind": by_kind,
        "enrichment_holds": [
            {
                "kind": kind,
                "status": status,
                "reason": reason,
                "count": count,
                "retry_at": available.isoformat(),
            }
            for (kind, status, reason), (count, available) in sorted(holds.items())
        ],
    }
