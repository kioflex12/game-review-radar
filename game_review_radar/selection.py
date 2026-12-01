from collections.abc import Callable
from dataclasses import replace

from .domain import DailySelection, SourcePage

BATCH_SIZE = 20
MAX_PAGES_PER_BATCH = 25


class SourceError(RuntimeError):
    def __init__(self, message: str, *, retry_after: int | None = None, retryable: bool = True):
        super().__init__(message)
        self.retry_after = retry_after
        self.retryable = retryable


def select_batch(
    cursor: DailySelection,
    seen: set[str],
    load_home: Callable[[], SourcePage],
    load_page: Callable[[int], SourcePage],
) -> tuple[str, list[str], DailySelection]:
    """Build a batch and advance only the returned cursor after all fetches succeed."""
    next_cursor = replace(cursor, buffer=list(cursor.buffer))
    selected: list[str] = []
    used = set(seen)

    def consume(slugs: list[str]) -> list[str]:
        rest = []
        for slug in slugs:
            if slug in used:
                continue
            if len(selected) == BATCH_SIZE:
                rest.append(slug)
            else:
                selected.append(slug)
                used.add(slug)
        return rest

    if not cursor.home_done:
        consume(list(load_home().slugs))
        next_cursor.home_done = True
        return "new_releases", selected, next_cursor

    next_cursor.buffer = consume(next_cursor.buffer)
    for _ in range(MAX_PAGES_PER_BATCH):
        if len(selected) == BATCH_SIZE or next_cursor.exhausted:
            return "see_all", selected, next_cursor
        page = load_page(next_cursor.next_page)
        if page.has_next and not any(slug not in used for slug in page.slugs):
            # One duplicate-only page is possible after release-order changes.
            # Continue under the per-batch request limit.
            next_cursor.next_page += 1
            continue
        next_cursor.buffer = consume(list(page.slugs))
        next_cursor.next_page += 1
        next_cursor.exhausted = not page.has_next

    if selected:
        return "see_all", selected, next_cursor
    raise SourceError("See All did not advance to any new games")
