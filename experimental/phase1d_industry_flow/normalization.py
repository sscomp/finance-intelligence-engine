"""Experimental Phase 1D normalizer for typed, already-attested inputs.

All constants are proposals. This module has no persistence or FIE imports.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from math import isfinite
from statistics import pstdev
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo

CONTRACT = "phase1d-candidate-v1"
TAIPEI = ZoneInfo("Asia/Taipei")
WINDOW = 20
MIN_CODES = 3
MIN_INDUSTRIES = 4
SOURCE_VARIANT = "twse_t86_all"
FOREIGN = "foreign_and_mainland_including_foreign_dealers"
TRUST = "investment_trust"
DEALER = "domestic_proprietary_dealer"
ACTORS = (FOREIGN, TRUST)
ObservationKey = tuple[date, str, str]


@dataclass(frozen=True)
class Session:
    day: date
    release_at: datetime
    completed: bool


@dataclass(frozen=True)
class Calendar:
    version: str
    sessions: tuple[Session, ...]


@dataclass(frozen=True)
class Roster:
    version: str
    scope: str
    effective_on: date
    known_at: datetime
    active_members: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True)
class Observation:
    day: date
    code: str
    actor: str
    net_shares: int
    unit: str
    cadence: str
    variant: str
    validated: bool
    published_at: datetime
    first_known_at: datetime
    revision: int
    source_key: str
    source_hash: str


@dataclass(frozen=True)
class Coverage:
    industry: str
    members: tuple[str, ...]
    expected_pairs: int
    valid_pairs: int
    issues: tuple[str, ...]


@dataclass(frozen=True)
class Reference:
    actor: str
    mean: float
    sigma: float


@dataclass(frozen=True)
class Flow:
    actor: str
    total_shares: int
    z: float


@dataclass(frozen=True)
class IndustryFlow:
    industry: str
    flows: tuple[Flow, ...]


@dataclass(frozen=True)
class Result:
    decision_at: datetime
    calendar_version: str
    roster_version: str
    scope: str
    active_count: int
    required_count: int
    contract: str = CONTRACT
    sessions: tuple[date, ...] = ()
    coverage: tuple[Coverage, ...] = ()
    eligible: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()
    references: tuple[Reference, ...] = ()
    output: tuple[IndustryFlow, ...] = ()
    evidence: tuple[Observation, ...] = ()


def _aware(value: datetime) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _select_window(calendar: Calendar, decision: datetime) -> tuple[Session, ...]:
    if (
        not calendar.version
        or len({s.day for s in calendar.sessions}) != len(calendar.sessions)
        or any(
            not _aware(session.release_at) or session.release_at.astimezone(TAIPEI).date() != session.day
            for session in calendar.sessions
        )
    ):
        raise ValueError("invalid_calendar")
    released = sorted(
        (s for s in calendar.sessions if s.release_at <= decision), key=lambda s: s.day
    )
    return tuple(released[-WINDOW:])


def _select_observations(
    observations: Iterable[Observation], days: set[date], codes: set[str], decision: datetime
) -> tuple[dict[ObservationKey, Observation], dict[ObservationKey, str], tuple[str, ...]]:
    histories = defaultdict(list)
    problems = defaultdict(set)
    blockers = set()
    for row in observations:
        if row.day not in days or row.code not in codes:
            continue
        if _aware(row.first_known_at) and row.first_known_at > decision:
            continue  # Later vintages have no effect on an earlier replay.
        if row.cadence != "daily" or row.variant != SOURCE_VARIANT:
            blockers.add(f"mixed_or_unverified_source:{row.day}/{row.code}")
            continue
        if row.actor == DEALER:
            continue  # A distinct, unselected actor.
        if row.actor not in ACTORS:
            blockers.add(f"actor_mapping_blocked:{row.day}/{row.code}/{row.actor}")
            continue
        key = row.day, row.code, row.actor
        if (
            not _aware(row.published_at)
            or not _aware(row.first_known_at)
            or row.published_at.astimezone(TAIPEI).date() < row.day
            or row.published_at > row.first_known_at
            or type(row.revision) is not int
            or row.revision < 1
            or not isinstance(row.source_key, str) or not row.source_key
            or not isinstance(row.source_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", row.source_hash)
        ):
            problems[key].add("invalid_availability_or_lineage")
            continue
        histories[key].append(row)

    selected = {}
    for key, history in histories.items():
        ordered = sorted(history, key=lambda row: row.revision)
        if len({row.revision for row in ordered}) != len(ordered):
            problems[key].add("duplicate_observation")
        if any(
            earlier.first_known_at > later.first_known_at
            for earlier, later in zip(ordered, ordered[1:])
        ):
            problems[key].add("inconsistent_revision_order")
        latest = ordered[-1]
        if latest.unit != "shares":
            problems[key].add("unverified_share_unit")
        if latest.validated is not True or type(latest.net_shares) is not int:
            problems[key].add("invalid_signed_shares")
        if key not in problems:
            selected[key] = latest
    diagnostics = {key: ",".join(sorted(reasons)) for key, reasons in problems.items()}
    return selected, diagnostics, tuple(sorted(blockers))


def _standardize(actor: str, totals: dict[str, int]) -> tuple[Reference, dict[str, float]]:
    values = tuple(totals.values())
    count = len(values)
    total = sum(values)
    try:
        mean = total / count
        sigma = pstdev(values)
        if not isfinite(mean) or not isfinite(sigma) or sigma <= 0:
            raise ValueError(f"invalid_dispersion:{actor}")
        # Center using integers before converting, to preserve small differences.
        z = {industry: ((value * count - total) / count) / sigma
             for industry, value in totals.items()}
    except OverflowError as exc:
        raise ValueError(f"invalid_dispersion:{actor}") from exc
    if not all(isfinite(value) for value in z.values()):
        raise ValueError(f"nonfinite_z:{actor}")
    return Reference(actor, mean, sigma), z


def normalize(
    observations: Iterable[Observation], calendar: Calendar, roster: Roster,
    decision_at: datetime, requested: Iterable[str] | None = None,
) -> Result:
    """Derive both actor z-scores on the same eligible cohort, or decline."""
    if not _aware(decision_at):
        raise ValueError("decision_at must include a UTC offset")
    decision = decision_at.astimezone(TAIPEI)
    active = len(roster.active_members)
    required = max(MIN_INDUSTRIES, (4 * active + 4) // 5)  # ceil(0.8 * active)
    result = Result(decision, calendar.version, roster.version, roster.scope, active, required)
    try:
        window = _select_window(calendar, decision)
    except ValueError as exc:
        return replace(result, issues=(str(exc),))
    days = tuple(s.day for s in window)
    result = replace(result, sessions=days)
    if len(days) != WINDOW or any(s.completed is not True for s in window):
        return replace(result, issues=("incomplete_session_window",))

    start = datetime.combine(days[0], time.min, TAIPEI)
    if (
        not roster.version or not roster.scope or not _aware(roster.known_at)
        or roster.known_at > start or roster.effective_on > start.date()
    ):
        return replace(result, issues=("roster_unavailable_at_window_start",))
    members = {
        industry: tuple(sorted(set(roster.active_members[industry])))
        for industry in sorted(roster.active_members)
    }
    outputs = set(members if requested is None else requested)
    if not outputs <= members.keys():
        return replace(result, issues=("requested_industry_outside_roster",))
    selected, invalid, blockers = _select_observations(
        observations, set(days), {code for codes in members.values() for code in codes}, decision
    )
    if blockers:
        return replace(result, issues=blockers)

    coverage = []
    totals = {actor: {} for actor in ACTORS}
    eligible = []
    evidence_keys = set()
    for industry, codes in members.items():
        issues = []
        if len(codes) < MIN_CODES:
            issues.append("insufficient_members")
        valid_pairs = 0
        industry_totals = dict.fromkeys(ACTORS, 0)
        industry_keys = []
        for day in days:
            for code in codes:
                keys = [(day, code, actor) for actor in ACTORS]
                missing = [key for key in keys if key not in selected]
                if missing:
                    for key in missing:
                        issues.append(f"{day}/{code}/{key[2]}:{invalid.get(key, 'missing')}")
                    continue
                valid_pairs += 1
                for key in keys:
                    industry_totals[key[2]] += selected[key].net_shares
                industry_keys.extend(keys)
        coverage.append(Coverage(industry, codes, len(codes) * WINDOW, valid_pairs, tuple(issues)))
        if not issues:
            eligible.append(industry)
            for actor in ACTORS:
                totals[actor][industry] = industry_totals[actor]
            evidence_keys.update(industry_keys)
    result = replace(
        result, coverage=tuple(coverage), eligible=tuple(eligible),
        evidence=tuple(selected[key] for key in sorted(evidence_keys)),
    )
    if len(eligible) < required:
        return replace(result, issues=("insufficient_paired_cohort",))
    try:
        foreign, foreign_z = _standardize(FOREIGN, totals[FOREIGN])
        trust, trust_z = _standardize(TRUST, totals[TRUST])
    except ValueError as exc:
        return replace(result, issues=(str(exc),))
    z_scores = {FOREIGN: foreign_z, TRUST: trust_z}
    output = tuple(
        IndustryFlow(industry, tuple(
            Flow(actor, totals[actor][industry], z_scores[actor][industry]) for actor in ACTORS
        ))
        for industry in eligible if industry in outputs
    )
    return replace(result, references=(foreign, trust), output=output)
