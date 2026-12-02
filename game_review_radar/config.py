from dataclasses import dataclass, field
from functools import lru_cache
from os import getenv
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Settings:
    database_url: str = field(
        default_factory=lambda: getenv(
            "DATABASE_URL", "postgresql+psycopg://radar:radar@127.0.0.1:5432/radar"
        ),
        repr=False,
    )
    timezone: ZoneInfo = field(
        default_factory=lambda: ZoneInfo(getenv("CATALOG_TIMEZONE", "Europe/Moscow"))
    )
    metacritic_enabled: bool = field(
        default_factory=lambda: getenv("METACRITIC_ENABLED", "false").strip().lower() == "true"
    )
    yandex_folder: str = field(default_factory=lambda: getenv("YANDEX_FOLDER_ID", ""))
    yandex_api_key: str = field(default_factory=lambda: getenv("YANDEX_API_KEY", ""), repr=False)
    yandex_model: str = field(
        default_factory=lambda: getenv("YANDEX_MODEL", "yandexgpt-lite/latest")
    )
    youtube_api_key: str = field(default_factory=lambda: getenv("YOUTUBE_API_KEY", ""), repr=False)
    video_discovery_enabled: bool = field(
        default_factory=lambda: (
            getenv("VIDEO_DISCOVERY_ENABLED") == "true" or bool(getenv("YOUTUBE_API_KEY"))
        )
    )
    operator_token: str = field(default_factory=lambda: getenv("OPERATOR_TOKEN", ""), repr=False)
    transcripts_dir: str = field(default_factory=lambda: getenv("TRANSCRIPTS_DIR", "./transcripts"))
    youtube_search_quota: int = field(
        default_factory=lambda: int(getenv("YOUTUBE_DAILY_SEARCHES", "100"))
    )

    supadata_api_key: str = field(
        default_factory=lambda: getenv("SUPADATA_API_KEY", "").strip(), repr=False
    )
    supadata_native_enabled: bool = field(
        default_factory=lambda: getenv("SUPADATA_NATIVE_ENABLED", "false").strip().lower() == "true"
    )
    supadata_auto_enabled: bool = field(
        default_factory=lambda: getenv("SUPADATA_AUTO_ENABLED", "false").strip().lower() == "true"
    )
    supadata_video_ids: frozenset[str] = field(
        default_factory=lambda: frozenset(
            getenv("SUPADATA_VIDEO_IDS", "").replace(",", " ").split()
        )
    )


@lru_cache
def settings() -> Settings:
    return Settings()
