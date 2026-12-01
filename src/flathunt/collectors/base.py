"""Collector interface and registry."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ..http import PoliteClient
from ..models import ListingCandidate


@dataclass
class CollectResult:
    candidates: list[ListingCandidate] = field(default_factory=list)
    # External ids seen on the index page this run, including ones not
    # re-fetched; used to keep `last_seen_at` fresh and detect removals.
    seen_external_ids: set[str] = field(default_factory=set)
    # True when the run saw the source's complete current stock, so listings
    # missing from it can be marked removed.
    complete: bool = False
    notes: list[str] = field(default_factory=list)


@dataclass
class CollectContext:
    client: PoliteClient
    # (source_id, external_id) -> hours since the listing was last fetched in detail,
    # or None if never seen. Lets collectors skip detail pages fetched recently.
    hours_since_fetch: Callable[[str, str], float | None]
    # (source_id, external_id) -> True if its detail page has never been read
    needs_detail: Callable[[str, str], bool] = lambda s, e: True


class Collector:
    kind: str = ""

    def __init__(self, source: dict[str, Any]):
        self.source = source
        self.source_id: str = source["id"]

    def collect(self, ctx: CollectContext) -> CollectResult:  # pragma: no cover - interface
        raise NotImplementedError


REGISTRY: dict[str, type[Collector]] = {}


def register(cls: type[Collector]) -> type[Collector]:
    REGISTRY[cls.kind] = cls
    return cls


def build(source: dict[str, Any]) -> Collector:
    from . import email_alerts, generic, hdwe, page_watch  # noqa: F401  (registers collectors)

    try:
        return REGISTRY[source["kind"]](source)
    except KeyError as exc:
        raise ValueError(f"unknown collector kind {source['kind']!r} for source {source['id']}") from exc
