"""Data passed between collectors, the pipeline and the database."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

# Evidence levels for every fact, as required by the brief:
# stated    - the listing says it explicitly
# inferred  - derived from listing text or data with a clear rule (e.g. "top floor")
# estimated - computed or guessed (e.g. sqm from bedrooms), lower confidence
STATED = "stated"
INFERRED = "inferred"
ESTIMATED = "estimated"

STATUS_AVAILABLE = "available"
STATUS_UNDER_OFFER = "under_offer"
STATUS_LET_AGREED = "let_agreed"
STATUS_REMOVED = "removed"
STATUS_UNKNOWN = "unknown"


@dataclass
class ListingCandidate:
    """One advert as seen on one source, before deduplication."""

    source_id: str
    external_id: str
    url: str
    title: str = ""
    address: str = ""
    postcode: str = ""
    lat: float | None = None
    lng: float | None = None
    rent_pcm: float | None = None
    rent_pw: float | None = None
    bedrooms: int | None = None
    bathrooms: int | None = None
    size_sqm: float | None = None
    size_sqft: float | None = None
    floor: str | None = None  # basement, lower_ground, ground, raised_ground, 1..n, top
    furnishing: str | None = None  # furnished, unfurnished, part_furnished, flexible
    available_from: str | None = None  # ISO date or "now"
    status: str = STATUS_UNKNOWN
    features: list[str] = field(default_factory=list)  # porter, lift, parking, ...
    description: str = ""
    agent_name: str = ""
    landlord_name: str = ""
    image_urls: list[str] = field(default_factory=list)
    floorplan_urls: list[str] = field(default_factory=list)
    channel: str = "website"  # website, portal_email, agency_email
    # field name -> evidence level (stated / inferred / estimated)
    evidence: dict[str, str] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    def set(self, name: str, value: Any, evidence: str = STATED) -> None:
        if value is None or value == "" or value == []:
            return
        setattr(self, name, value)
        self.evidence[name] = evidence

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
