from dataclasses import dataclass, field


@dataclass(frozen=True)
class SourcePage:
    slugs: tuple[str, ...]
    has_next: bool = False


@dataclass(frozen=True)
class Rating:
    platform: str
    label: str
    metascore: int | None
    userscore: float | None


@dataclass(frozen=True)
class GameData:
    slug: str
    title: str
    description: str
    cover: str | None = None
    video: str | None = None
    developers: tuple[str, ...] = ()
    genres: tuple[str, ...] = ()
    ratings: tuple[Rating, ...] = ()
    critic_reviews: tuple["Review", ...] | None = None
    player_reviews: tuple["Review", ...] | None = None


@dataclass(frozen=True)
class Review:
    text: str
    url: str
    platform: str
    score: int | float | None = None


@dataclass
class DailySelection:
    home_done: bool = False
    next_page: int = 1
    buffer: list[str] = field(default_factory=list)
    exhausted: bool = False
