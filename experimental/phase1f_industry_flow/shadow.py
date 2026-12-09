"""Explicit offline entry point for independently attested Industry inputs.

This interface reads and writes no stores. Callers verify the referenced
evidence, including the archive headers and each observation's source hash,
before supplying already-attested inputs.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from typing import Iterable, Mapping

from experimental.phase1d_industry_flow.normalization import (
    Calendar,
    Observation,
    Result,
    Roster,
    normalize,
)
from experimental.phase1e_industry_flow.selection import Selection, select_daily


@dataclass(frozen=True)
class RosterAudit:
    duplicates: tuple[tuple[str, str], ...]
    overlaps: tuple[tuple[str, frozenset[str]], ...]


def audit_roster(members: Mapping[str, tuple[str, ...]]) -> RosterAudit:
    """Report repeated group/code memberships and exact cross-group assignments."""
    duplicates = []
    groups = defaultdict(set)
    for industry, codes in members.items():
        if not _identifier(industry):
            raise ValueError("invalid_roster_industry")
        if not isinstance(codes, tuple) or any(not _identifier(code) for code in codes):
            raise ValueError(f"invalid_roster_members:{industry}")
        for code, count in Counter(codes).items():
            groups[code].add(industry)
            if count > 1:
                duplicates.append((industry, code))
    return RosterAudit(
        tuple(sorted(duplicates)),
        tuple((code, frozenset(industries)) for code, industries in sorted(groups.items())
              if len(industries) > 1),
    )


@dataclass(frozen=True)
class Instrument:
    venue: str
    kind: str
    evidence_ref: str


@dataclass(frozen=True)
class RosterPolicy:
    scope: str
    decision_ref: str
    eligible_segments: frozenset[tuple[str, str]]
    # These are the exact authorized cross-group memberships for this roster.
    overlaps: Mapping[str, frozenset[str]]


@dataclass(frozen=True)
class Attestations:
    roster: str = ""
    calendar_and_releases: str = ""
    source_variant_and_headers: str = ""
    actor_components: str = ""
    share_units_and_validity: str = ""
    daily_cadence: str = ""
    availability_and_revisions: str = ""


@dataclass(frozen=True)
class ShadowResult:
    roster_audit: RosterAudit
    attestations: Attestations
    roster_policy_ref: str | None
    issues: tuple[str, ...]
    selection: Selection | None = None
    normalization: Result | None = None


def _present(value: str) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _identifier(value: str) -> bool:
    return _present(value) and value == value.strip()


def evaluate_shadow(
    observations: Iterable[Observation],
    calendar: Calendar,
    roster: Roster,
    decision_at: datetime,
    *,
    policy: RosterPolicy | None,
    instruments: Mapping[str, Instrument],
    attestations: Attestations,
    requested: Iterable[str] | None = None,
    synthetic_replay: bool = False,
) -> ShadowResult:
    """Run the candidate only after roster eligibility and source checks pass.

    The caller must explicitly declare a synthetic replay.
    The roster is the full active population within the supplied scope.
    Supply venue and instrument evidence for every member. Resolve exclusions
    in the attested roster upstream so its active industry denominator is explicit.
    The candidate freezes the roster at window-start midnight Taipei and
    withholds output when the selected release window is incomplete.
    """
    if synthetic_replay is not True:
        return ShadowResult(RosterAudit((), ()), attestations, None, ("synthetic_replay_required",))

    policy_ref = policy.decision_ref if policy is not None else None
    try:
        audit = audit_roster(roster.active_members)
    except ValueError as error:
        return ShadowResult(RosterAudit((), ()), attestations, policy_ref, (str(error),))
    issues = [
        f"duplicate_roster_member:{industry}/{code}" for industry, code in audit.duplicates
    ]
    if not _identifier(roster.version):
        issues.append("invalid_roster_version")
    if type(roster.effective_on) is not date:
        issues.append("invalid_roster_effective_date")
    if not _identifier(calendar.version):
        issues.append("invalid_calendar_version")
    for field, reference in vars(attestations).items():
        if not _present(reference):
            issues.append(f"missing_attestation:{field}")

    overlaps = dict(audit.overlaps)
    approved_overlaps = policy.overlaps if policy is not None and _present(policy.decision_ref) else {}
    for code in sorted(overlaps.keys() | approved_overlaps.keys()):
        if overlaps.get(code) != approved_overlaps.get(code):
            issues.append(f"unresolved_roster_overlap:{code}")

    if policy is None or not _present(policy.decision_ref) or not policy.eligible_segments:
        issues.append("missing_roster_eligibility_policy")
    else:
        if not _identifier(roster.scope) or policy.scope != roster.scope:
            issues.append("roster_scope_mismatch")
        codes = {code for members in roster.active_members.values() for code in members}
        for code in sorted(codes):
            instrument = instruments.get(code)
            if instrument is None or not _present(instrument.evidence_ref):
                issues.append(f"missing_instrument_eligibility:{code}")
            elif not _identifier(instrument.venue) or not _identifier(instrument.kind):
                issues.append(f"invalid_instrument_eligibility:{code}")
            elif (instrument.venue, instrument.kind) not in policy.eligible_segments:
                issues.append(f"instrument_outside_eligible_scope:{code}")

    if issues:
        return ShadowResult(audit, attestations, policy_ref, tuple(issues))
    rows = tuple(observations)
    if any(not isinstance(row, Observation) for row in rows):
        return ShadowResult(audit, attestations, policy_ref, ("untyped_observation",))
    try:
        selection = select_daily(rows, decision_at)
    except ValueError as error:
        return ShadowResult(audit, attestations, policy_ref, (str(error),))
    normalization = normalize(selection.daily, calendar, roster, decision_at, requested)
    return ShadowResult(audit, attestations, policy_ref, normalization.issues, selection, normalization)
