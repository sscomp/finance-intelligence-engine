"""Tests for phase3.freshness_rollup — the score-level freshness summary.

Pure-function tests: no DB, no clock, no filesystem.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from phase3.freshness import FreshnessStatus  # noqa: E402
from phase3.freshness_rollup import (  # noqa: E402
    FRESHNESS_SEVERITY,
    ROLLUP_POLICY_SOURCE,
    freshness_rank,
    is_usable,
    rollup_freshness,
    worst_status,
)


def _m(status: str, data_class: str = "macro_daily", age: int | None = 0) -> dict[str, object]:
    md: dict[str, object] = {"freshness_status": status, "data_class": data_class}
    if age is not None:
        md["freshness_age"] = age
    return md


class TestWorstStatus(unittest.TestCase):
    def test_empty_is_fresh(self) -> None:
        self.assertEqual(worst_status([]), "FRESH")

    def test_severity_order(self) -> None:
        self.assertEqual(worst_status(["FRESH", "STALE"]), "STALE")
        self.assertEqual(worst_status(["STALE", "UNAVAILABLE"]), "UNAVAILABLE")
        self.assertEqual(worst_status(["UNAVAILABLE", "EXPIRED"]), "EXPIRED")
        self.assertEqual(worst_status(["EXPIRED", "FRESH"]), "EXPIRED")

    def test_severity_table_is_ordered(self) -> None:
        self.assertLess(
            FRESHNESS_SEVERITY["FRESH"], FRESHNESS_SEVERITY["STALE"]
        )
        self.assertLess(
            FRESHNESS_SEVERITY["STALE"], FRESHNESS_SEVERITY["UNAVAILABLE"]
        )
        self.assertLess(
            FRESHNESS_SEVERITY["UNAVAILABLE"], FRESHNESS_SEVERITY["EXPIRED"]
        )


class TestRollupFreshness(unittest.TestCase):
    def test_no_tagged_entries_returns_empty(self) -> None:
        self.assertEqual(rollup_freshness([]), {})
        self.assertEqual(
            rollup_freshness([("s1", {"source_table": "macro_daily"})]), {}
        )

    def test_all_fresh(self) -> None:
        out = rollup_freshness(
            [("m-gdp", _m("FRESH", age=0)), ("m-vix", _m("FRESH", age=0))]
        )
        self.assertEqual(out["status"], "FRESH")
        self.assertEqual(out["total"], 2)
        self.assertEqual(out["counts"], {"FRESH": 2, "STALE": 0, "EXPIRED": 0, "UNAVAILABLE": 0})
        self.assertEqual(out["non_fresh_signal_ids"], {})
        self.assertEqual(out["policy"], ROLLUP_POLICY_SOURCE)

    def test_counts_and_traceability(self) -> None:
        out = rollup_freshness(
            [
                ("s-exp", _m("EXPIRED", "stock_monthly", age=90)),
                ("s-stale", _m("STALE", "stock_monthly", age=40)),
                ("s-fresh", _m("FRESH", "stock_monthly", age=5)),
                ("s-na", {"freshness_status": "UNAVAILABLE", "data_class": "macro_daily"}),
            ]
        )
        self.assertEqual(out["status"], "EXPIRED")
        self.assertEqual(out["total"], 4)
        self.assertEqual(
            out["counts"], {"FRESH": 1, "STALE": 1, "EXPIRED": 1, "UNAVAILABLE": 1}
        )
        self.assertEqual(out["non_fresh_signal_ids"], {
            "EXPIRED": ["s-exp"],
            "STALE": ["s-stale"],
            "UNAVAILABLE": ["s-na"],
        })

    def test_by_data_class_oldest_age_is_per_class(self) -> None:
        out = rollup_freshness(
            [
                ("a", _m("STALE", "macro_daily", age=2)),
                ("b", _m("FRESH", "macro_daily", age=0)),
                ("c", _m("FRESH", "stock_monthly", age=30)),
            ]
        )
        by = out["by_data_class"]
        self.assertEqual(sorted(by), ["macro_daily", "stock_monthly"])
        self.assertEqual(by["macro_daily"]["status"], "STALE")
        self.assertEqual(by["macro_daily"]["oldest_age"], 2)
        self.assertEqual(by["macro_daily"]["total"], 2)
        self.assertEqual(by["stock_monthly"]["oldest_age"], 30)

    def test_untagged_entries_counted_but_not_classified(self) -> None:
        out = rollup_freshness(
            [("a", _m("FRESH")), ("b", {"source_table": "macro_daily"})]
        )
        self.assertEqual(out["total"], 1)
        self.assertEqual(out["untagged"], 1)

    def test_all_untagged_returns_empty_even_with_unknown_status(self) -> None:
        self.assertEqual(
            rollup_freshness([("a", {"freshness_status": "BOGUS"})]), {}
        )

    def test_deterministic_across_input_order(self) -> None:
        rows = [
            ("z-exp", _m("EXPIRED", "industry_derived", age=80)),
            ("a-stale", _m("STALE", "industry_derived", age=40)),
            ("m-fresh", _m("FRESH", "macro_daily", age=0)),
        ]
        self.assertEqual(
            rollup_freshness(rows), rollup_freshness(list(reversed(rows)))
        )

    def test_non_mapping_metadata_is_ignored(self) -> None:
        out = rollup_freshness([("a", "not-a-mapping")])  # type: ignore[list-item]
        self.assertEqual(out, {})

    def test_bool_age_is_not_treated_as_age(self) -> None:
        md = {"freshness_status": "FRESH", "data_class": "macro_daily", "freshness_age": True}
        out = rollup_freshness([("a", md)])
        self.assertIsNone(out["by_data_class"]["macro_daily"]["oldest_age"])

    def test_enum_status_and_invalid_age(self) -> None:
        for age in (-1, float("inf"), float("nan")):
            with self.subTest(age=age):
                summary = rollup_freshness([("a", _m(FreshnessStatus.STALE, age=age))])
                self.assertEqual(summary["status"], "STALE")
                self.assertIsNone(summary["by_data_class"]["macro_daily"]["oldest_age"])


class TestUsability(unittest.TestCase):
    def test_expired_blocks_use(self) -> None:
        self.assertFalse(is_usable({"status": "EXPIRED"}))

    def test_unavailable_blocks_use(self) -> None:
        self.assertFalse(is_usable({"status": "UNAVAILABLE"}))

    def test_stale_warns_but_stays_usable(self) -> None:
        self.assertTrue(is_usable({"status": "STALE"}))

    def test_absent_provenance_is_not_a_finding(self) -> None:
        self.assertTrue(is_usable({}))
        self.assertTrue(is_usable(None))

    def test_rank_matches_severity(self) -> None:
        self.assertEqual(freshness_rank(None), 0)
        self.assertEqual(freshness_rank({"status": "STALE"}), 1)
        self.assertEqual(freshness_rank({"status": "EXPIRED"}), 3)


if __name__ == "__main__":
    unittest.main()
