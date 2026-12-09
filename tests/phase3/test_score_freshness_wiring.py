"""Wiring tests: freshness metadata must survive signals → bundle → score.

Covers the chain added for score-level freshness and passage locators:

    Signal.metadata (freshness, from phase3.bridge.seed_signals)
        → InputBuilder.provenance
        → InputBundle.freshness (roll-up)
        → ScoreBreakdown.freshness
        → explain_score() / GraphWriter score node

Plus :class:`phase3.datamodel.evidence.SourceLocator` round-trips and
backward compatibility with evidence payloads written before it existed.
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from phase3.datamodel import Evidence, ScoreBreakdown, SourceLocator, make_quote_sha256  # noqa: E402
from phase3.datamodel.signals import Signal, SignalSource  # noqa: E402
from phase3.graph.in_memory_store import GraphStore  # noqa: E402
from phase3.pipeline import LoadedSignals  # noqa: E402
from phase3.pipeline.graph_writer import GraphWriter, make_score_node_id  # noqa: E402
from phase3.pipeline.input_builder import InputBuilder  # noqa: E402
from phase3.pipeline.scoring_pipeline import ScoringPipeline  # noqa: E402
from phase3.scoring.explain import explain_score  # noqa: E402
from phase3.scoring.macro import MacroScorer  # noqa: E402

TS = datetime(2026, 12, 9, tzinfo=timezone.utc)
DATE = "2026-12-08"


def _signal(
    signal_type: str,
    value: float,
    *,
    status: str | None = "FRESH",
    age: int | None = 0,
    data_class: str = "macro_daily",
) -> Signal:
    metadata: dict[str, object] = {"source_table": "macro_daily"}
    if status is not None:
        metadata.update(
            {
                "freshness_status": status,
                "freshness_age": age,
                "data_class": data_class,
                "source_date": "2026-12-08",
                "requested_date": DATE,
                "day_type": "trading",
            }
        )
    return Signal(
        signal_id=f"sig-{signal_type}",
        entity_type="macro",
        entity_id="global",
        signal_type=signal_type,
        value=value,
        unit="index",
        direction="neutral",
        timestamp=TS,
        source=SignalSource(source_id="macro_history", source_type="macro"),
        date_bucket=DATE,
        metadata=metadata,
    )


class _FakeLoader:
    def __init__(self, signals: list[Signal]) -> None:
        self._signals = signals

    def load(self, filters=None) -> LoadedSignals:  # noqa: ANN001
        return LoadedSignals(signals=list(self._signals))


class TestSourceLocator(unittest.TestCase):
    def test_round_trip(self) -> None:
        loc = SourceLocator(
            document_id="0000320193-25-000079",
            section="Item 7",
            page=42,
            char_start=1200,
            char_end=1480,
            quote_sha256=make_quote_sha256("Net sales increased 6% to $391.0 billion"),
            source_url="https://www.sec.gov/Archives/edgar/data/320193/x.htm",
        )
        self.assertEqual(SourceLocator.from_dict(loc.to_dict()), loc)
        self.assertFalse(loc.is_empty())

    def test_empty_locator(self) -> None:
        self.assertTrue(SourceLocator().is_empty())

    def test_rejects_negative_offsets(self) -> None:
        with self.assertRaises(ValueError):
            SourceLocator(char_start=-1)
        with self.assertRaises(ValueError):
            SourceLocator(page=-3)

    def test_rejects_inverted_range(self) -> None:
        with self.assertRaises(ValueError):
            SourceLocator(char_start=100, char_end=10)

    def test_rejects_malformed_hash(self) -> None:
        with self.assertRaises(ValueError):
            SourceLocator(quote_sha256="deadbeef")

    def test_rejects_zero_page_and_trailing_newline_in_hash(self) -> None:
        with self.assertRaises(ValueError):
            SourceLocator(page=0)
        with self.assertRaises(ValueError):
            SourceLocator(quote_sha256=make_quote_sha256("quote") + "\n")

    def test_quote_hash_ignores_whitespace_rewrap(self) -> None:
        a = make_quote_sha256("Net sales increased 6%\n to $391.0 billion")
        b = make_quote_sha256("Net sales increased 6% to $391.0 billion")
        self.assertEqual(a, b)
        self.assertNotEqual(a, make_quote_sha256("Net sales increased 7% to $391.0 billion"))


class TestEvidenceLocator(unittest.TestCase):
    def test_evidence_round_trip_with_locator(self) -> None:
        ev = Evidence(
            evidence_id="ev-1",
            source_type="sec",
            source_ref="10-K",
            raw_value="391.0",
            description="net sales",
            timestamp=TS,
            locator=SourceLocator(document_id="acc-1", section="Item 7", page=42),
        )
        payload = ev.to_dict()
        self.assertEqual(payload["locator"]["page"], 42)
        self.assertEqual(Evidence.from_dict(payload), ev)

    def test_evidence_without_locator_is_backward_compatible(self) -> None:
        legacy = {
            "evidence_id": "ev-2",
            "source_type": "rss",
            "source_ref": "feed",
            "raw_value": "0.6",
            "description": "sentiment",
            "timestamp": TS.isoformat(),
            "weight": None,
            "schema_version": "3.0",
            "metadata": {},
        }
        ev = Evidence.from_dict(legacy)
        self.assertIsNone(ev.locator)
        self.assertIsNone(ev.to_dict()["locator"])


class TestInputBuilderFreshness(unittest.TestCase):
    def test_provenance_and_rollup(self) -> None:
        builder = InputBuilder()
        bundle = builder.build_macro(
            [_signal("vix", 22.0, status="FRESH"), _signal("gdp_yoy", 1.5, status="STALE", age=2)],
            entity_id="global",
            date_bucket=DATE,
        )
        self.assertEqual(bundle.freshness["status"], "STALE")
        self.assertEqual(bundle.freshness["total"], 2)
        liquidity = bundle.dimensions["liquidity"]
        self.assertIn("sig-vix", liquidity.provenance)
        self.assertEqual(liquidity.provenance["sig-vix"]["freshness_status"], "FRESH")
        # The narrow provenance copy must not drag the whole signal payload.
        self.assertNotIn("source_table", liquidity.provenance["sig-vix"])

    def test_untagged_signals_produce_empty_rollup(self) -> None:
        bundle = InputBuilder().build_macro(
            [_signal("vix", 22.0, status=None)], entity_id="global", date_bucket=DATE
        )
        self.assertEqual(bundle.freshness, {})
        self.assertEqual(bundle.dimensions["liquidity"].provenance, {})


class TestPipelinePropagation(unittest.TestCase):
    def _run(self, signals: list[Signal]):
        pipeline = ScoringPipeline(
            signal_loader=_FakeLoader(signals),
            input_builder=InputBuilder(),
            macro_scorer=MacroScorer(as_of=TS),
        )
        return pipeline.run_macro(date_bucket=DATE)

    def test_score_breakdown_carries_rollup(self) -> None:
        result = self._run(
            [_signal("vix", 22.0, status="FRESH"), _signal("gdp_yoy", 1.5, status="EXPIRED", age=9)]
        )
        self.assertEqual(result.score.breakdown.freshness["status"], "EXPIRED")
        self.assertIn("sig-gdp_yoy", result.score.breakdown.freshness["non_fresh_signal_ids"]["EXPIRED"])

    def test_breakdown_round_trip_keeps_freshness(self) -> None:
        result = self._run([_signal("vix", 22.0, status="STALE", age=2)])
        payload = result.score.breakdown.to_dict()
        self.assertEqual(payload["freshness"]["status"], "STALE")
        self.assertEqual(ScoreBreakdown.from_dict(payload).freshness, payload["freshness"])

    def test_legacy_breakdown_keeps_positional_version_and_accepts_missing_freshness(self) -> None:
        breakdown = ScoreBreakdown(
            "macro", "macro", "global", 0.0, 0.0, [], [], TS, "legacy", TS, [], "3.0",
        )
        self.assertEqual(breakdown.schema_version, "3.0")
        self.assertEqual(breakdown.freshness, {})
        payload = breakdown.to_dict()
        del payload["freshness"]
        self.assertEqual(ScoreBreakdown.from_dict(payload), breakdown)

    def test_untagged_run_leaves_freshness_empty(self) -> None:
        result = self._run([_signal("vix", 22.0, status=None)])
        self.assertEqual(result.score.breakdown.freshness, {})

    def test_explain_score_surfaces_expired_warning(self) -> None:
        result = self._run([_signal("vix", 22.0, status="EXPIRED", age=9)])
        expl = explain_score(result.score.breakdown)
        self.assertEqual(expl["freshness"]["status"], "EXPIRED")
        self.assertIn("EXPIRED", expl["summary_zh"])

    def test_explain_score_has_no_warning_when_fresh(self) -> None:
        result = self._run([_signal("vix", 22.0, status="FRESH")])
        expl = explain_score(result.score.breakdown)
        self.assertNotIn("⚠", expl["summary_zh"])

    def test_graph_node_carries_freshness(self) -> None:
        result = self._run([_signal("vix", 22.0, status="STALE", age=2)])
        store = GraphStore()
        GraphWriter(store).write(result)
        # The score node is stamped with the breakdown timestamp's date,
        # not the signal date bucket (scorer as_of = TS).
        node_id = make_score_node_id("macro", "global", TS.date().isoformat())
        node = store.get_node(node_id)
        self.assertIsNotNone(node)
        self.assertEqual(node.metadata["freshness"]["status"], "STALE")


if __name__ == "__main__":
    unittest.main()
