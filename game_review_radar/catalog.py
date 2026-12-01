import math
import re
from collections import Counter

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from .db import Game, PlatformScore

PAGE_SIZE = 24


def escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def catalog(session: Session, query: str, platform: str, sort: str, page: int):
    score = PlatformScore.userscore if sort.startswith("userscore") else PlatformScore.metascore
    ratings = select(PlatformScore.slug, func.max(score).label("score")).group_by(
        PlatformScore.slug
    )
    if platform:
        ratings = ratings.where(PlatformScore.platform == platform)
    ranked = ratings.subquery()
    statement = select(Game, ranked.c.score)
    if platform:
        statement = statement.join(ranked, ranked.c.slug == Game.slug)
    else:
        statement = statement.outerjoin(ranked, ranked.c.slug == Game.slug)
    if query:
        statement = statement.where(Game.title.ilike(f"%{escape_like(query)}%", escape="\\"))
    count = session.scalar(select(func.count()).select_from(statement.subquery())) or 0
    pages = max(1, math.ceil(count / PAGE_SIZE))
    page = min(page, pages)
    score_order = ranked.c.score.asc() if sort.endswith("_asc") else ranked.c.score.desc()
    rows = session.execute(
        statement.options(selectinload(Game.ratings))
        .order_by(score_order.nulls_last(), func.lower(Game.title), Game.slug)
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE)
    )
    selected = []
    for game, score_value in rows:
        eligible = [
            rating
            for rating in game.ratings
            if (not platform or rating.platform == platform)
            and (rating.userscore if sort.startswith("userscore") else rating.metascore)
            == score_value
        ]
        selected.append(
            (game, score_value, eligible[0].label if eligible and score_value is not None else "")
        )
    platforms = session.execute(
        select(PlatformScore.platform, func.min(PlatformScore.label))
        .group_by(PlatformScore.platform)
        .order_by(func.min(PlatformScore.label))
    ).all()
    return selected, platforms, count, pages, page


def _tokens(text: str) -> Counter:
    return Counter(re.findall(r"[^\W\d_]{3,}", text.casefold()))


def _cosine(left: Counter, right: Counter) -> float:
    if not left or not right:
        return 0.0
    product = sum(amount * right[word] for word, amount in left.items())
    magnitude = math.sqrt(sum(x * x for x in left.values()) * sum(x * x for x in right.values()))
    return product / magnitude


def similar_games(session: Session, game: Game, limit: int = 5) -> list:
    base_genres = {genre.casefold() for genre in game.genres}
    base_terms = _tokens(game.description)
    matches = []
    for slug, title, description, genres in session.execute(
        select(Game.slug, Game.title, Game.description, Game.genres).where(Game.slug != game.slug)
    ):
        overlap = base_genres & {genre.casefold() for genre in genres}
        semantic = _cosine(base_terms, _tokens(description))
        weight = len(overlap) + semantic
        if overlap or semantic >= 0.15:
            reason = (
                ", ".join(genre for genre in game.genres if genre.casefold() in overlap)
                if overlap
                else "Похожее описание"
            )
            matches.append((-weight, title.casefold(), slug, title, reason))
    matches.sort()
    return [(slug, title, reason) for _, _, slug, title, reason in matches[:limit]]
