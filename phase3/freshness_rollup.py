"""Roll per-signal freshness metadata up into a score-level summary.

Why this exists
---------------
:mod:`phase3.freshness` classifies *one* source at a time and stamps
the result onto a ``SignalRecord.metadata`` (see
``phase3.bridge.seed_signals``). A score, however, is computed from
many signals of different data classes (macro / stock / institutional
/ industry). An operator looking at a score needs one answer to
"can I use this number?" — and, when the answer is no, needs to know
*which* signals are the reason.

This module is the missing aggregation step. It is **pure**: no I/O,
no clock, no DB. Callers pass ``(signal_id, metadata)`` pairs; this
module returns a deterministic, JSON-serialisable summary.

Severity ordering
-----------------
``EXPIRED > UNAVAILABLE > STALE > FRESH``.

Rationale: EXPIRED is the only state that both (a) violates the
governance hard-expiry and (b) still carries a value that could be
mistaken for usable. UNAVAILABLE (no data at all) is reported above
STALE because a missing input silently defaults to a neutral
contribution, which is harder to notice than a stale-but-present
one. This ordering is about *how loudly to warn*, not about data
quality.

Unit caveat
-----------
Ages are expressed in the unit of their data class (trading days for
``macro_daily``, calendar days for the rest — see
``FRESHNESS_POLICY``). They are therefore **not comparable across
classes**, so the roll-up never reports a single global age. It
reports the oldest entry per class, labelled with that class.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Iterable, Mapping

from phase3.freshness import FreshnessStatus

#: Severity used for the aggregate status (higher wins).
FRESHNESS_SEVERITY: dict[str, int] = {
    "FRESH": 0,
    "STALE": 1,
    "UNAVAILABLE": 2,
    "EXPIRED": 3,
}

#: Statuses this module understands (mirrors FreshnessStatus).
KNOWN_STATUSES: tuple[str, ...] = ("FRESH", "STALE", "EXPIRED", "UNAVAILABLE")

#: Reported alongside every roll-up so a consumer can tell which policy
#: produced the classification.
ROLLUP_POLICY_SOURCE = "phase3.freshness:FRESHNESS_POLICY"


def worst_status(statuses: Iterable[str]) -> str:
    """Return the most severe status in ``statuses`` (FRESH if empty)."""
    worst = "FRESH"
    for status in statuses:
        if FRESHNESS_SEVERITY.get(status, -1) > FRESHNESS_SEVERITY.get(worst, -1):
            worst = status
    return worst


def rollup_freshness(
    entries: Iterable[tuple[str, Mapping[str, Any]]],
) -> dict[str, Any]:
    """Aggregate per-signal freshness metadata into a score summary.

    Args:
        entries: ``(signal_id, metadata)`` pairs. ``metadata`` is the
            signal's metadata dict; only the ``freshness_status``,
            ``freshness_age`` and ``data_class`` keys are read and
            everything else is ignored, so callers can pass the full
            metadata mapping safely.

    Returns:
        ``{}`` when no entry carries a recognised ``freshness_status``
        (absence of freshness metadata is represented by absence, not
        by a fabricated status). Otherwise a dict with:

        ``status``
            Worst status across all entries.
        ``counts``
            ``{FRESH: n, STALE: n, EXPIRED: n, UNAVAILABLE: n}``,
            always all four keys.
        ``total``
            Number of classified entries.
        ``by_data_class``
            ``{data_class: {status, counts, total, oldest_age}}``,
            keys sorted.
        ``non_fresh_signal_ids``
            ``{status: [signal_id, ...]}`` for STALE / EXPIRED /
            UNAVAILABLE, ids sorted.
        ``policy``
            Pointer to the classification policy in force.
        ``untagged``
            Number of unclassified inputs, included when positive.
    """
    counts: Counter[str] = Counter()
    by_class: dict[str, dict[str, Any]] = {}
    non_fresh: dict[str, list[str]] = {}
    untagged = 0

    for signal_id, metadata in entries:
        if not isinstance(metadata, Mapping):
            untagged += 1
            continue
        raw_status = metadata.get("freshness_status")
        status = (
            raw_status.value if isinstance(raw_status, FreshnessStatus)
            else str(raw_status or "").strip().upper()
        )
        if status not in KNOWN_STATUSES:
            untagged += 1
            continue

        counts[status] += 1
        data_class = str(metadata.get("data_class", "") or "unknown")
        slot = by_class.setdefault(
            data_class,
            {
                "status": "FRESH",
                "counts": {s: 0 for s in KNOWN_STATUSES},
                "total": 0,
                "oldest_age": None,
            },
        )
        slot["counts"][status] += 1
        slot["total"] += 1
        slot["status"] = worst_status((slot["status"], status))

        age = metadata.get("freshness_age")
        if (
            isinstance(age, (int, float))
            and not isinstance(age, bool)
            and 0 <= age < float("inf")
        ):
            current = slot["oldest_age"]
            if current is None or age > current:
                slot["oldest_age"] = int(age)

        if status != "FRESH":
            non_fresh.setdefault(status, []).append(str(signal_id))

    total = sum(counts.values())
    if total == 0:
        return {}

    summary: dict[str, Any] = {
        "status": worst_status(counts.keys()),
        "counts": {s: counts.get(s, 0) for s in KNOWN_STATUSES},
        "total": total,
        "by_data_class": {k: by_class[k] for k in sorted(by_class)},
        "non_fresh_signal_ids": {
            k: sorted(v) for k, v in sorted(non_fresh.items())
        },
        "policy": ROLLUP_POLICY_SOURCE,
    }
    if untagged:
        summary["untagged"] = untagged
    return summary


def freshness_rank(summary: Mapping[str, Any] | None) -> int:
    """Numeric severity of a roll-up summary (0 when absent/unknown)."""
    if not summary:
        return 0
    return FRESHNESS_SEVERITY.get(str(summary.get("status", "")), 0)


def is_usable(summary: Mapping[str, Any] | None) -> bool:
    """Return the advisory usability verdict for a score's direct inputs.

    EXPIRED and UNAVAILABLE return False. STALE returns True with a warning
    in the score explanation. An absent summary preserves legacy behavior.
    The scoring and persistence paths do not gate on this verdict.
    """
    return freshness_rank(summary) < FRESHNESS_SEVERITY["UNAVAILABLE"]


__all__ = [
    "FRESHNESS_SEVERITY",
    "KNOWN_STATUSES",
    "ROLLUP_POLICY_SOURCE",
    "rollup_freshness",
    "worst_status",
    "freshness_rank",
    "is_usable",
]
