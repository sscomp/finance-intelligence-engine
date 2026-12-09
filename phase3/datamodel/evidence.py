"""Evidence — provenance for a single data point that fed a score."""
from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from phase3.datamodel._version import SCHEMA_VERSION

_HEX64 = re.compile(r"[0-9a-f]{64}")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def make_quote_sha256(text: str) -> str:
    """Hash the whitespace-normalized quotation so a reader can detect drift.

    Whitespace is normalised (collapsed, stripped) before hashing:
    re-wrapping a paragraph must not change the hash, but editing a
    number inside it must.
    """
    normalised = " ".join(str(text).split())
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SourceLocator:
    """Passage-level pointer back into the source document.

    ``Evidence.source_ref`` is a coarse pointer (URL / API path /
    config key). That is enough to find *which* filing or page fed a
    score, but not enough to re-verify *which passage* did — two
    scores can cite the same 10-K while relying on different
    paragraphs. When the source is a long document (10-K, earnings
    transcript, PDF manual, industry report), record the exact
    passage here.

    All fields are optional so a locator can be built incrementally
    (e.g. a PDF source knows the page, a web source knows the section
    anchor). ``quote_sha256`` stores a digest of the normalized quotation.
    Section, page and URL describe the citation as supplied by its caller.
    A representation-specific resolver determines what can be verified.
    """

    document_id: str = ""  # accession number / Drive file id / stable doc key
    section: str = ""  # e.g. "Item 7", "MD&A", "p.12 表3"
    page: int | None = None  # 1-based page number for paginated sources
    char_start: int | None = None  # 0-based offset into the extracted text
    char_end: int | None = None
    quote_sha256: str = ""  # sha256 of the normalised quoted passage
    source_url: str = ""  # canonical deep link when one exists

    def __post_init__(self) -> None:
        if self.page is not None and int(self.page) < 1:
            raise ValueError(f"SourceLocator.page must be >= 1, got {self.page!r}")
        for name in ("char_start", "char_end"):
            value = getattr(self, name)
            if value is not None and int(value) < 0:
                raise ValueError(f"SourceLocator.{name} must be >= 0, got {value!r}")
        if (
            self.char_start is not None
            and self.char_end is not None
            and int(self.char_end) < int(self.char_start)
        ):
            raise ValueError(
                "SourceLocator.char_end must be >= char_start "
                f"({self.char_end!r} < {self.char_start!r})"
            )
        if self.quote_sha256 and not _HEX64.fullmatch(self.quote_sha256):
            raise ValueError(
                "SourceLocator.quote_sha256 must be 64 lowercase hex chars"
            )

    def is_empty(self) -> bool:
        return not any(
            (
                self.document_id,
                self.section,
                self.page is not None,
                self.char_start is not None,
                self.char_end is not None,
                self.quote_sha256,
                self.source_url,
            )
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "section": self.section,
            "page": self.page,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "quote_sha256": self.quote_sha256,
            "source_url": self.source_url,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SourceLocator":
        return cls(
            document_id=str(data.get("document_id") or ""),
            section=str(data.get("section") or ""),
            page=_opt_int(data.get("page")),
            char_start=_opt_int(data.get("char_start")),
            char_end=_opt_int(data.get("char_end")),
            quote_sha256=str(data.get("quote_sha256") or ""),
            source_url=str(data.get("source_url") or ""),
        )


def _opt_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    # Retain integer strings from older payloads without rounding floats
    # or accepting booleans as document offsets or page numbers.
    if type(value) is not int and not isinstance(value, str):
        raise ValueError("SourceLocator offsets and page must be integers")
    return int(value)


@dataclass(frozen=True)
class Evidence:
    """A single piece of provenance attached to a score or weighted signal.

    The 'weight' field records the *actual* contribution of this evidence
    in the calculation that produced the parent score (e.g. 0.087 if it
    was 8.7% of the weighted sum). It is informational, not a re-computation
    input.
    """

    evidence_id: str  # sha256(source_type+ref+raw_value)[:16]
    source_type: str  # "yfinance" | "rss" | "t86" | "config" | "computed"
    source_ref: str  # original URL / API path / config key
    raw_value: str  # original value as string (for debug)
    description: str  # human-readable: "yfinance PE ratio 32.8"
    timestamp: datetime
    weight: float | None = None
    schema_version: str = SCHEMA_VERSION
    metadata: dict[str, Any] = field(default_factory=dict)
    locator: SourceLocator | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "source_type": self.source_type,
            "source_ref": self.source_ref,
            "raw_value": self.raw_value,
            "description": self.description,
            "timestamp": self.timestamp.isoformat(),
            "weight": self.weight,
            "schema_version": self.schema_version,
            "metadata": dict(self.metadata),
            "locator": self.locator.to_dict() if self.locator is not None else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Evidence":
        locator_raw = data.get("locator")
        if isinstance(locator_raw, SourceLocator):
            locator: SourceLocator | None = locator_raw
        elif isinstance(locator_raw, dict):
            locator = SourceLocator.from_dict(locator_raw)
        else:
            locator = None
        return cls(
            evidence_id=data["evidence_id"],
            source_type=data["source_type"],
            source_ref=data["source_ref"],
            raw_value=data["raw_value"],
            description=data["description"],
            timestamp=datetime.fromisoformat(data["timestamp"]),
            weight=data.get("weight"),
            schema_version=data.get("schema_version", SCHEMA_VERSION),
            metadata=dict(data.get("metadata") or {}),
            locator=locator,
        )


def locator_metadata(evidence: Iterable[Evidence]) -> dict[str, list[dict[str, Any]]]:
    """Project stored citations and mark the unresolved claims for explainers."""
    locators = [
        {
            "evidence_id": item.evidence_id,
            "source_ref": item.source_ref,
            "locator": item.locator.to_dict(),
            "verification_status": "unverified",
            "advisory_fields": ["source_ref", "locator.section", "locator.page", "locator.source_url"],
        }
        for item in evidence
        if item.locator is not None and not item.locator.is_empty()
    ]
    return {"evidence_locators": locators} if locators else {}


def make_evidence_id(source_type: str, source_ref: str, raw_value: str) -> str:
    """sha256-derived 16-char id. Stable across runs."""
    import hashlib

    payload = f"{source_type}|{source_ref}|{raw_value}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]
