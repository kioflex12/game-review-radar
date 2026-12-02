import json
import re
import ssl
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from itertools import zip_longest
from time import monotonic, sleep
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from lxml import html
from lxml.html import HtmlElement

from .domain import GameData, Rating, Review, SourcePage
from .selection import SourceError

BASE = "https://www.metacritic.com"
BROWSE = "/browse/game/all/all/all-time/new/"
_GAME_PATH = re.compile(r"/game/([a-z0-9][a-z0-9-]{0,199})/?")
_PLATFORM = re.compile(r"[a-z0-9][a-z0-9-]{0,79}")
_SCORE = {
    "critic": re.compile(r"^Metascore\s+(\d{1,3})(?:\s|$)", re.I),
    "user": re.compile(r"^User\s*score\s+(\d{1,2}(?:\.\d+)?)(?:\s|$)", re.I),
}


def _nodes(node: HtmlElement, testid: str) -> list[HtmlElement]:
    return node.xpath("descendant-or-self::*[@data-testid=$tag]", tag=testid)


def _first(node: HtmlElement, testid: str) -> HtmlElement | None:
    return next(iter(_nodes(node, testid)), None)


def _text(node: HtmlElement | None) -> str:
    return " ".join(node.text_content().split()) if node is not None else ""


def _url(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    absolute = urljoin(BASE, value)
    parsed = urlsplit(absolute)
    if parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password:
        return absolute
    return None


def _slugs(containers: list[HtmlElement]) -> tuple[str, ...]:
    found: dict[str, None] = {}
    for card in containers:
        for href in card.xpath("descendant-or-self::a/@href"):
            target = urlsplit(urljoin(BASE, href))
            match = _GAME_PATH.fullmatch(target.path)
            if target.hostname == "www.metacritic.com" and match:
                found[match.group(1)] = None
    return tuple(found)


def parse_home(doc: HtmlElement) -> SourcePage:
    carousel = _first(doc, "new-game-release-carousel")
    if carousel is None:
        raise SourceError("Metacritic did not return the New Releases section")
    slugs = _slugs(_nodes(carousel, "product-card"))
    if not slugs:
        raise SourceError("New Releases is present but its game cards could not be read")
    return SourcePage(slugs)


def parse_browse(doc: HtmlElement) -> SourcePage:
    cards = _nodes(doc, "filter-results")
    slugs = _slugs(cards)
    if not slugs:
        title = " ".join(doc.xpath("//h1//text()")).lower()
        body = _text(doc).lower()
        if "games by release date" in title and (
            "no results" in body or "no games found" in body or "no results found" in body
        ):
            return SourcePage(())
        raise SourceError("See All game cards could not be read")
    if len(slugs) != len(cards):
        raise SourceError("See All returned duplicate or unreadable game cards")
    arrow = _first(doc, "pagination-arrow-next")
    if arrow is None:
        return SourcePage(slugs)
    tags = (arrow, arrow.getparent())
    disabled = any(
        tag is not None
        and (
            tag.get("aria-disabled") == "true"
            or tag.get("disabled") is not None
            or "cursor-not-allowed" in tag.get("class", "")
            or "pointer-events-none" in tag.get("class", "")
        )
        for tag in tags
    )
    return SourcePage(slugs, has_next=not disabled)


def _game_metadata(doc: HtmlElement) -> dict:
    for source in doc.xpath('//script[@type="application/ld+json"]/text()'):
        try:
            data = json.loads(source)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "VideoGame":
            return data
    return {}


def _score(node: HtmlElement, kind: str) -> int | float | None:
    for label in node.xpath(".//@aria-label | .//@title"):
        match = _SCORE[kind].search(label)
        if match:
            number = int(match[1]) if kind == "critic" else float(match[1])
            if 0 <= number <= (100 if kind == "critic" else 10):
                return number
    return None


def _platform_slug(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", label.casefold()).strip("-")


def parse_game(doc: HtmlElement, slug: str) -> GameData:
    meta = _game_metadata(doc)
    hero = _first(doc, "product-hero")
    title = _text(_first(doc, "hero-title")) or str(meta.get("name") or "")
    if hero is None or not title:
        raise SourceError("Game page structure was not recognized")
    canonical = urlsplit(str(meta.get("url") or ""))
    if canonical.path and canonical.path.rstrip("/") != f"/game/{slug}":
        raise SourceError("Game page identity did not match the requested game")
    dev = _first(hero, "hero-summary-developer")
    developer_names = []
    if dev is not None:
        for node in dev.xpath("./p/*[self::a or self::span] | ./a | ./span"):
            name = _text(node).strip(" ,")
            if name and name not in ("Developer:", "Developers:"):
                developer_names.append(name)
    developers = tuple(dict.fromkeys(developer_names))
    genre = meta.get("genre") or []
    genres = (
        (genre,)
        if isinstance(genre, str)
        else tuple(item for item in genre if isinstance(item, str))
    )
    image = meta.get("image")
    if not isinstance(image, list):
        image = [image]
    # The card image uses the site's uncropped asset when it is available.
    assets = hero.xpath('.//img[contains(@src, "/catalog/")]/@src')
    assets += [entry.get("url") if isinstance(entry, dict) else entry for entry in image]
    cover = next((link for value in assets if (link := _url(value))), None)

    trailers = meta.get("trailer")
    if not isinstance(trailers, list):
        trailers = [trailers]
    video = next(
        (
            link
            for trailer in trailers
            if isinstance(trailer, dict)
            for key in ("embedUrl", "contentUrl", "url")
            if (link := _url(trailer.get(key)))
        ),
        None,
    )

    platforms: dict[str, Rating] = {}
    for card in _nodes(doc, "product-score-card"):
        target = urlsplit(card.get("href") or card.get("to") or "")
        platform = parse_qs(target.query).get("platform", [""])[0]
        labels = card.xpath('.//*[contains(@class, "i-mc-platform:")]/@title')
        if not _PLATFORM.fullmatch(platform):
            continue
        label = (labels[0] if labels else platform.replace("-", " ").title()).strip()
        meta_score = _score(card, "critic")
        platforms[platform] = Rating(
            platform, label, int(meta_score) if meta_score is not None else None, None
        )
    for wrapper in _nodes(hero, "global-score-wrapper"):
        links = wrapper.xpath(".//a/@href")
        for href in links:
            platform = parse_qs(urlsplit(href).query).get("platform", [""])[0]
            if platform in platforms or not _PLATFORM.fullmatch(platform):
                continue
            labels = meta.get("gamePlatform") or []
            labels = [labels] if isinstance(labels, str) else labels
            label = next(
                (
                    label
                    for label in labels
                    if isinstance(label, str) and _platform_slug(label) == platform
                ),
                platform.replace("-", " ").title(),
            )
            platforms[platform] = Rating(platform, label, None, None)
    all_labels = meta.get("gamePlatform")
    for label in all_labels if isinstance(all_labels, list) else []:
        if isinstance(label, str) and not any(
            _platform_slug(item.label) == _platform_slug(label) for item in platforms.values()
        ):
            platform = _platform_slug(label)
            if _PLATFORM.fullmatch(platform) and platform not in platforms:
                platforms[platform] = Rating(platform, label, None, None)
    if not platforms:
        raise SourceError("No Metacritic platform identifiers could be read from the game page")
    return GameData(
        slug,
        title,
        str(meta.get("description") or _text(_first(hero, "hero-summary"))),
        cover,
        video,
        developers,
        genres,
        tuple(platforms.values()),
    )


def parse_review_page(
    doc: HtmlElement, kind: str, platform: Rating, source_url: str
) -> tuple[int | float | None, list[Review]]:
    header = _text(_first(doc, "subpage-header-platform"))
    if not header or _platform_slug(header) not in {
        _platform_slug(platform.label),
        platform.platform,
    }:
        raise SourceError(f"Metacritic returned a different platform than {platform.label}")
    overview = _first(doc, "score-card-overview")
    container = _first(doc, "product-reviews")
    if overview is None and container is None:
        raise SourceError(f"Review page structure was not recognized for {platform.label}")
    rows = []
    for card in _nodes(doc, "review-card"):
        quote = _text(_first(card, "review-quote-text"))
        if not quote or quote.upper() in {"[SPOILER ALERT]", "SPOILER ALERT"}:
            continue
        link = _first(card, "review-full-review-link")
        reference = _url(link.get("href")) if link is not None else None
        rows.append(Review(quote, reference or source_url, platform.label, _score(card, kind)))
    return (_score(overview, kind) if overview is not None else None), rows


def _retry_after(value: str) -> int | None:
    if value.isdigit():
        return int(value)
    try:
        retry_at = parsedate_to_datetime(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return max(0, int((retry_at - datetime.now(UTC)).total_seconds()))


class Metacritic:
    def __init__(self) -> None:
        self.http = httpx.Client(
            base_url=BASE,
            timeout=httpx.Timeout(12, connect=5),
            transport=httpx.HTTPTransport(retries=1),
            headers={"User-Agent": "GameReviewRadar/0.1"},
        )
        self._last_request = 0.0

    def close(self) -> None:
        self.http.close()

    def _read(self, path: str, params: dict | None = None) -> HtmlElement:
        sleep(max(0, 0.45 - (monotonic() - self._last_request)))
        self._last_request = monotonic()
        try:
            response = self.http.get(path, params=params)
        except httpx.ConnectTimeout:
            raise SourceError("Metacritic: истекло время установки соединения.") from None
        except httpx.TimeoutException:
            raise SourceError("Metacritic: истекло время ожидания ответа.") from None
        except httpx.RequestError as error:
            cause: BaseException | None = error
            while cause is not None:
                if isinstance(cause, ssl.SSLCertVerificationError):
                    raise SourceError("Metacritic: не удалось проверить TLS-сертификат.") from None
                cause = cause.__cause__
            raise SourceError("Metacritic: сетевая ошибка при получении страницы.") from None
        if response.status_code != 200:
            status = response.status_code
            raise SourceError(
                f"Metacritic responded with HTTP {status}",
                retryable=status in {408, 429} or status >= 500,
                retry_after=_retry_after(response.headers.get("Retry-After", "")),
            )
        try:
            return html.fromstring(response.content)
        except (ValueError, html.etree.ParserError):
            raise SourceError("Metacritic returned unreadable HTML") from None

    def home(self) -> SourcePage:
        return parse_home(self._read("/game/"))

    def browse_page(self, page: int) -> SourcePage:
        return parse_browse(self._read(BROWSE, {"page": page} if page > 1 else None))

    def _reviews(
        self, slug: str, kind: str, platform: Rating
    ) -> tuple[int | float | None, list[Review]]:
        path = f"/game/{slug}/{kind}-reviews/"
        params = {"platform": platform.platform}
        url = str(self.http.build_request("GET", path, params=params).url)
        return parse_review_page(self._read(path, params), kind, platform, url)

    def game(self, slug: str) -> GameData:
        if not _GAME_PATH.fullmatch(f"/game/{slug}/"):
            raise SourceError("Invalid Metacritic game identifier", retryable=False)
        data = parse_game(self._read(f"/game/{slug}/"), slug)
        score_rows = []
        critic_pages = []
        player_pages = []
        for platform in data.ratings:
            metascore, critics = self._reviews(slug, "critic", platform)
            userscore, players = self._reviews(slug, "user", platform)
            critic_pages.append(critics)
            player_pages.append(players)
            score_rows.append(
                replace(
                    platform,
                    metascore=int(metascore) if metascore is not None else None,
                    userscore=userscore,
                )
            )
        return replace(
            data,
            ratings=tuple(score_rows),
            critic_reviews=tuple(_select_reviews(critic_pages)),
            player_reviews=tuple(_select_reviews(player_pages)),
        )

    def reviews(self, slug: str, kind: str, platforms: list[Rating]) -> list[Review]:
        audience = "critic" if kind == "critics" else "user"
        pages = [self._reviews(slug, audience, platform)[1] for platform in platforms]
        return _select_reviews(pages)


def _select_reviews(pages: list[list[Review]]) -> list[Review]:
    across_platforms: Iterator = zip_longest(*pages)
    selected: dict[str, Review] = {}
    for group in across_platforms:
        for review in group:
            if review is None:
                continue
            selected.setdefault(review.text.casefold(), review)
            if len(selected) == 30:
                return list(selected.values())
    return list(selected.values())
