from dataclasses import asdict

import pytest
from lxml import html

from game_review_radar.domain import DailySelection, Rating, SourcePage
from game_review_radar.metacritic import (
    Metacritic,
    parse_browse,
    parse_game,
    parse_home,
    parse_review_page,
)
from game_review_radar.selection import SourceError, select_batch


def test_new_releases_first_then_see_all_fills_from_saved_tail():
    home = [f"first-{index}" for index in range(20)]
    cursor = DailySelection()
    mode, selected, cursor = select_batch(cursor, set(), lambda: SourcePage(tuple(home)), None)
    assert mode == "new_releases"
    assert selected == home

    games = [f"game-{index}" for index in range(50)]
    requested = []

    def load(page):
        requested.append(page)
        return SourcePage(tuple(home + games), has_next=True)

    mode, selected, cursor = select_batch(cursor, set(home), None, load)
    assert mode == "see_all"
    assert selected == games[:20]
    assert requested == [1]
    _, second, cursor = select_batch(cursor, set(home + selected), None, None)
    assert second == games[20:40]
    assert cursor.buffer == games[40:]


def test_failed_page_leaves_the_original_cursor_unchanged():
    cursor = DailySelection(home_done=True, next_page=3, buffer=["saved"])

    def load(page):
        if page == 3:
            return SourcePage(("next",), True)
        raise SourceError("temporary error")

    with pytest.raises(SourceError):
        select_batch(cursor, set(), None, load)
    assert asdict(cursor) == {
        "home_done": True,
        "next_page": 3,
        "buffer": ["saved"],
        "exhausted": False,
    }


def test_home_selects_only_the_new_release_carousel():
    doc = html.fromstring("""
    <main>
      <a href="/game/promoted/">Promoted</a>
      <section data-testid="new-game-release-carousel">
        <article data-testid="product-card"><a href="/game/new-game/">New</a></article>
        <article data-testid="product-card"><a href="/game/new-game/">Duplicate</a></article>
      </section>
      <section><article data-testid="product-card"><a href="/game/upcoming/">Upcoming</a></article></section>
    </main>
    """)
    assert parse_home(doc) == SourcePage(("new-game",))
    with pytest.raises(SourceError):
        parse_home(html.fromstring("<main>Unexpected placeholder</main>"))


def test_browse_uses_game_cards_in_order_and_stops_at_disabled_next():
    doc = html.fromstring("""
    <main>
      <a href="/game/promoted/">Promoted</a>
      <div data-testid="filter-results"><a href="/game/newer/">Newer</a></div>
      <div data-testid="filter-results"><a href="/game/older/">Older</a></div>
      <button disabled data-testid="pagination-arrow-next">Next</button>
    </main>
    """)
    assert parse_browse(doc) == SourcePage(("newer", "older"))


def test_card_reads_canonical_metadata_and_platform_identifiers():
    doc = html.fromstring("""
    <html><head><script type="application/ld+json">
      {"@type":"VideoGame","name":"Checklist","description":"A complete description",
       "url":"https://www.metacritic.com/game/checklist/","image":"/a/cover.jpg",
       "trailer":{"embedUrl":"https://cdn.jwplayer.com/players/checklist.html"},
       "genre":["Puzzle"],"gamePlatform":["PC","PlayStation 5"]}
    </script></head><body>
      <div data-testid="product-hero">
        <h1 data-testid="hero-title">Checklist</h1>
        <div data-testid="hero-summary-developer"><a href="/company/indie/">Indie</a></div>
      </div>
      <div data-testid="product-score-card" to="/game/checklist/critic-reviews/?platform=pc"><span class="i-mc-platform:pc" title="PC"></span></div>
      <a data-testid="product-score-card" href="/game/checklist/critic-reviews/?platform=playstation-5"><span class="i-mc-platform:ps5" title="PlayStation 5"></span></a>
    </body></html>
    """)
    card = parse_game(doc, "checklist")
    assert card.description == "A complete description"
    assert card.developers == ("Indie",)
    assert card.cover == "https://www.metacritic.com/a/cover.jpg"
    assert card.video == "https://cdn.jwplayer.com/players/checklist.html"
    assert [row.platform for row in card.ratings] == ["pc", "playstation-5"]
    with pytest.raises(SourceError):
        parse_game(doc, "different-game")


def test_review_score_is_verified_on_the_requested_platform():
    doc = html.fromstring("""
    <main>
      <p data-testid="subpage-header-platform">PC</p>
      <div data-testid="score-card-overview"><div aria-label="User score 7.7 out of 10">7.7</div></div>
      <section data-testid="product-reviews">
        <div data-testid="review-card"><p data-testid="review-quote-text">Great puzzles.</p></div>
        <div data-testid="review-card"><p data-testid="review-quote-text">[SPOILER ALERT]</p></div>
      </section>
    </main>
    """)
    source = "https://www.metacritic.com/game/checklist/user-reviews/?platform=pc"
    score, reviews = parse_review_page(doc, "user", Rating("pc", "PC", None, None), source)
    assert score == 7.7
    assert len(reviews) == 1
    assert reviews[0].url == source
    with pytest.raises(SourceError):
        parse_review_page(doc, "user", Rating("playstation-5", "PlayStation 5", None, None), source)

def test_card_reads_unlinked_studios_and_uses_uncropped_source_cover():
    doc = html.fromstring("""
    <script type="application/ld+json">
      {"@type":"VideoGame","name":"Checklist","gamePlatform":["PC"],
       "image":{"url":"/a/social-crop.jpg"},
       "trailer":[{"url":"javascript:bad()"},{"url":"/game/checklist/videos/launch/"}]}
    </script>
    <div data-testid="product-hero">
      <h1 data-testid="hero-title">Checklist</h1>
      <div data-testid="hero-summary-developer">
        <p><span>Developer:</span><span>Studio A</span>, <a href="/company/studio-b/">Studio B</a></p>
      </div>
      <img src="/a/img/catalog/full.jpg?fit=contain">
    </div>
    """)
    card = parse_game(doc, "checklist")
    assert card.developers == ("Studio A", "Studio B")
    assert card.cover == "https://www.metacritic.com/a/img/catalog/full.jpg?fit=contain"
    assert card.video == "https://www.metacritic.com/game/checklist/videos/launch/"


def test_ios_platform_alias_is_deduplicated_and_uses_the_working_review_url(monkeypatch):
    game_page = html.fromstring("""
    <script type="application/ld+json">
      {"@type":"VideoGame","name":"Checklist","gamePlatform":["iOS (iPhone/iPad)"]}
    </script>
    <div data-testid="product-hero">
      <div data-testid="global-score-wrapper"><a href="?platform=ios-iphoneipad">iOS</a></div>
    </div>
    """)
    review_page = html.fromstring("""
    <p data-testid="subpage-header-platform">iOS (iPhone/iPad)</p>
    <div data-testid="score-card-overview" aria-label="User score 7.7 out of 10"></div>
    """)
    calls = []

    def read(path, params=None):
        calls.append((path, params))
        return review_page if params else game_page

    source = Metacritic()
    monkeypatch.setattr(source, "_read", read)
    try:
        game = source.game("checklist")
        assert game.ratings == (Rating("ios-iphoneipad", "iOS (iPhone/iPad)", None, None),)
        assert calls == [("/game/checklist/", None)]
        assert source.reviews("checklist", "players", list(game.ratings)) == (
            [], {"ios-iphoneipad": 7.7}
        )
        assert calls[-1] == ("/game/checklist/user-reviews/", {"platform": "ios-iphoneipad"})
    finally:
        source.close()
