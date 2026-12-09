"""Experimental selection of daily rows from already-attested T86 observations."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Iterable

from experimental.phase1d_industry_flow.normalization import (
    ACTORS, DEALER, SOURCE_VARIANT, TAIPEI, Observation,
)


@dataclass(frozen=True, order=True)
class SourceIdentity:
    day: date
    code: str
    actor: str
    revision: int
    source_key: str
    source_hash: str
    published_at: datetime
    first_known_at: datetime


@dataclass(frozen=True)
class Selection:
    daily: tuple[Observation, ...]
    excluded_rolling: tuple[SourceIdentity, ...]
    excluded_later_known_daily: tuple[SourceIdentity, ...]


def _aware(value: datetime) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _validate(row: Observation) -> SourceIdentity:
    label = f"{row.day}/{row.code}/{row.actor}/{row.revision} ({row.source_key!r})"
    if row.cadence not in ("daily", "rolling"):
        raise ValueError(f"unknown_cadence: {label}: {row.cadence!r}")
    if row.variant != SOURCE_VARIANT:
        raise ValueError(f"unverified_source_variant: {label}")
    if row.unit != "shares":
        raise ValueError(f"unverified_share_unit: {label}: {row.unit!r}")
    if row.actor not in (*ACTORS, DEALER):
        raise ValueError(f"unattested_actor: {label}")
    if (
        type(row.day) is not date or not isinstance(row.code, str) or not row.code.strip()
        or type(row.revision) is not int or row.revision < 1
        or not isinstance(row.source_key, str) or not row.source_key.strip()
        or not isinstance(row.source_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", row.source_hash)
    ):
        raise ValueError(f"invalid_identity: {label}")
    if (
        not _aware(row.published_at) or not _aware(row.first_known_at)
        or row.published_at.astimezone(TAIPEI).date() < row.day
        or row.published_at > row.first_known_at
    ):
        raise ValueError(f"invalid_availability: {label}")
    return SourceIdentity(
        row.day, row.code, row.actor, row.revision, row.source_key, row.source_hash,
        row.published_at, row.first_known_at,
    )


def select_daily(observations: Iterable[Observation], decision_at: datetime) -> Selection:
    """Partition one typed source batch and record every rolling or later-known daily row.

    Check metadata and duplicate daily revisions before applying availability.
    The normalizer owns the session, roster, revision selection and value checks.
    """
    if not _aware(decision_at):
        raise ValueError("decision_at must include a UTC offset")

    daily = {}
    seen_daily = set()
    excluded_rolling = []
    excluded_later = []
    for row in observations:
        identity = _validate(row)
        if row.cadence == "rolling":
            excluded_rolling.append(identity)
            continue

        key = row.day, row.code, row.actor, row.revision
        if key in seen_daily:
            raise ValueError(f"duplicate_daily_revision: {key!r} ({row.source_key!r})")
        seen_daily.add(key)
        if row.first_known_at > decision_at:
            excluded_later.append(identity)
        else:
            daily[key] = row

    return Selection(
        tuple(daily[key] for key in sorted(daily)),
        tuple(sorted(excluded_rolling)),
        tuple(sorted(excluded_later)),
    )
