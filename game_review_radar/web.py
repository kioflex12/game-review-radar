import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from secrets import compare_digest
from urllib.parse import urlencode

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from .catalog import catalog, similar_games
from .config import settings
from .db import Enrichment, Game, engine_for
from .queue import enqueue, run_snapshot
from .yandex import VIDEO_OPINION_VERSION, publishable_opinion

ROOT = Path(__file__).parent
app = FastAPI(title="Game Review Radar", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
templates = Jinja2Templates(directory=ROOT / "templates")
SORTS = {
    "metascore_desc": "Metascore по убыванию",
    "metascore_asc": "Metascore по возрастанию",
    "userscore_desc": "Userscore по убыванию",
    "userscore_asc": "Userscore по возрастанию",
}


def score_band(score: float | None, scale: int) -> str:
    if score is None:
        return "missing"
    if score >= 0.75 * scale:
        return "positive"
    if score >= 0.5 * scale:
        return "mixed"
    return "negative"


templates.env.globals["score_band"] = score_band


def database() -> Session:
    return Session(engine_for(settings().database_url))


@app.get("/healthz")
def health():
    return {"status": "ok"}


@app.get("/readyz")
def ready():
    try:
        with database() as session:
            session.execute(text("SELECT slug FROM games LIMIT 1"))
    except SQLAlchemyError:
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return {"status": "ready"}


@app.get("/")
@app.get("/catalog/results", include_in_schema=False)
def index(
    request: Request,
    q: str = Query("", max_length=120),
    platform: str = Query("", max_length=80),
    sort: str = "metascore_desc",
    page: int = Query(1, ge=1),
):
    sort = sort if sort in SORTS else "metascore_desc"
    q = q.strip()
    with database() as session:
        games, platforms, total, pages, page = catalog(session, q, platform, sort, page)

    def page_url(number: int) -> str:
        return "?" + urlencode({"q": q, "platform": platform, "sort": sort, "page": number})

    return templates.TemplateResponse(
        request=request,
        name="catalog_results.html" if request.url.path == "/catalog/results" else "index.html",
        context={
            "games": games,
            "platforms": platforms,
            "total": total,
            "pages": pages,
            "page": page,
            "q": q,
            "platform": platform,
            "sort": sort,
            "sorts": SORTS,
            "page_url": page_url,
            "source_enabled": settings().metacritic_enabled,
        },
    )


@app.get("/games/{slug}")
def detail(request: Request, slug: str):
    with database() as session:
        game = session.scalar(
            select(Game).options(selectinload(Game.ratings)).where(Game.slug == slug)
        )
        if game is None:
            raise HTTPException(404, "Игра не найдена")
        summaries = {
            job.kind: job
            for job in session.scalars(select(Enrichment).where(Enrichment.slug == slug))
        }
        related = similar_games(session, game)
        headline_scores = []
        for field in ("metascore", "userscore"):
            rated = [rating for rating in game.ratings if getattr(rating, field) is not None]
            best = max(rated, key=lambda rating: getattr(rating, field), default=None)
            headline_scores.append((getattr(best, field), best.label) if best else (None, None))
    return templates.TemplateResponse(
        request=request,
        name="game.html",
        context={
            "game": game,
            "summaries": summaries,
            "related": related,
            "headline_scores": headline_scores,
            "video_opinion_version": VIDEO_OPINION_VERSION,
            "publishable_opinion": publishable_opinion,
        },
    )


def snapshot() -> dict:
    with database() as session:
        result = run_snapshot(session)
    for worker in result["workers"]:
        heartbeat = datetime.fromisoformat(worker["heartbeat"])
        worker["online"] = (datetime.now(UTC) - heartbeat).total_seconds() < 180
    result["source_enabled"] = settings().metacritic_enabled
    return result


@app.get("/monitor")
def monitor(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="monitor.html",
        context={"operator_enabled": bool(settings().operator_token)},
    )


@app.get("/api/status")
def status():
    return snapshot()


@app.get("/api/events")
async def events(request: Request):
    async def stream():
        previous = None
        while not await request.is_disconnected():
            current = json.dumps(await asyncio.to_thread(snapshot), ensure_ascii=False)
            yield f"data: {current}\n\n" if current != previous else ": heartbeat\n\n"
            previous = current
            await asyncio.sleep(4)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/runs", status_code=202)
def manual_run(token: str = Header("", alias="X-Operator-Token")):
    config = settings()
    if not config.operator_token or not compare_digest(
        token.encode(), config.operator_token.encode()
    ):
        raise HTTPException(403, "Требуется ключ оператора")
    if not config.metacritic_enabled:
        raise HTTPException(409, "Источник Metacritic пока не подключён")
    with database() as session, session.begin():
        run, created = enqueue(session, datetime.now(config.timezone), scheduled=False)
        return {"run_id": run.id, "created": created}
