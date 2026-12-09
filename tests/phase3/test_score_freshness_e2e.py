"""Exercise bridge and score freshness with isolated, synthetic SQLite data."""
from __future__ import annotations

import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from db import DDL_INSTITUTIONAL_DAILY, DDL_MACRO_DAILY, DDL_STOCK_MONTHLY
from phase3.bridge.seed_signals import seed_from_macro_history
from phase3.datamodel.scores import ScoreBreakdown
from phase3.freshness import freshness_metadata
from phase3.freshness_rollup import is_usable
from phase3.graph.explain_score import explain_score as explain_graph_score
from phase3.graph.sqlite_store import SQLiteGraphStore
from phase3.persistence.score_repo import ScoreRepository
from phase3.persistence.signal_repo import SignalRecord, SignalRepository
from phase3.persistence.sqlite import SQLiteStore
from phase3.pipeline.graph_writer import GraphWriter
from phase3.pipeline.scoring_pipeline import ScoringPipeline
from phase3.pipeline.signal_loader import SignalLoader
from phase3.pipeline.snapshot_writer import SnapshotWriter
from phase3.scoring.company import CompanyScorer
from phase3.scoring.explain import explain_score
from phase3.scoring.industry import IndustryScorer
from phase3.scoring.macro import MacroScorer


DATE = "2026-12-08"
AS_OF = datetime.fromisoformat(DATE).replace(tzinfo=timezone.utc)


class TestScoreFreshnessE2E(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = self.enterContext(TemporaryDirectory(prefix="fie-freshness-"))
        root = Path(temp_dir)
        self.source = root / "history-fixture.db"
        self.target = root / "intelligence.db"
        self.industry_config = root / "industry.json"
        self.industry_config.write_text(
            '{"semiconductors": {"supply_chain": {"TSMC": "2330", "UMC": "2303"}}}',
            encoding="utf-8",
        )
        with closing(sqlite3.connect(self.source)) as conn, conn:
            conn.executescript(DDL_MACRO_DAILY + ";" + DDL_STOCK_MONTHLY + ";" + DDL_INSTITUTIONAL_DAILY)
            conn.executemany(
                "INSERT INTO macro_daily (date, vix, dxy, yield_spread) VALUES (?, ?, ?, ?)",
                [("2026-12-04", 18.4, 101.2, 0.32), ("2026-12-09", 30.0, 110.0, 2.5)],
            )
            conn.execute(
                "INSERT INTO stock_monthly (date, code, name, sector, roe, pe_trailing) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("2026-11-30", "2330", "TSMC", "semiconductors", 0.24, 22.7),
            )
            conn.executemany(
                "INSERT INTO institutional_daily (date, code, foreign_net, prop_net, trading_days) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    ("2026-09-30", "2330", 1500, 300, None),
                    ("2026-09-30", "2303", -200, 70, 0),
                    ("2026-09-30", "2317", 9000, 800, 20),  # outside this industry
                    ("2026-09-29", "2330", 2000, 400, 20),  # earlier snapshot
                    ("2026-12-09", "2330", 3000, 500, 20),  # future snapshot
                ],
            )

    def seed(self, requested_date: str = DATE, **source_dates: str) -> dict:
        return seed_from_macro_history(
            source_db=str(self.source),
            target_db=str(self.target),
            company_codes=["2330"],
            institutional_codes=["2330"],
            industry_ids=["semiconductors"],
            industry_config_path=str(self.industry_config),
            auto_resolve_dates=True,
            requested_date=requested_date,
            **source_dates,
        )

    @staticmethod
    def pipeline(store: SQLiteStore) -> ScoringPipeline:
        return ScoringPipeline(
            signal_loader=SignalLoader(SignalRepository(store)),
            macro_scorer=MacroScorer(as_of=AS_OF),
            industry_scorer=IndustryScorer(as_of=AS_OF),
            company_scorer=CompanyScorer(as_of=AS_OF),
            sink=SnapshotWriter(ScoreRepository(store)),
        )

    def test_bridge_freshness_reloads_from_signal_snapshot_and_graph(self) -> None:
        seed = self.seed()
        self.assertEqual(seed["resolved_dates"], {
            "macro_date": "2026-12-04",
            "company_date": "2026-11-30",
            "institutional_date": "2026-09-30",
        })
        self.assertEqual(seed["total"], 9)

        cases = [
            ("macro", "global", "macro_daily", "STALE", 2, 3, "2026-12-04", "trading"),
            ("industry", "semiconductors", "industry_derived", "EXPIRED", 69, 1, "2026-09-30", "calendar"),
            ("company", "2330", "stock_monthly", "FRESH", 8, 2, "2026-11-30", "calendar"),
        ]
        with SQLiteStore(self.target) as store, SQLiteGraphStore(self.target) as graph:
            # The legacy bridge emits raw T86 flows. Add a scoreable industry
            # fixture to verify that expiry is advisory even for a used factor.
            SignalRepository(store).upsert(SignalRecord(
                signal_id="fixture-industry-rs",
                entity_type="industry",
                entity_id="semiconductors",
                signal_type="rs_rating",
                value=70.0,
                unit="percentile",
                direction="neutral",
                timestamp="2026-09-30T00:00:00Z",
                date_bucket=DATE,
                source_id="fixture-industry",
                source_type="fixture",
                ref="history-fixture.db",
                metadata=freshness_metadata("2026-09-30", DATE, "industry_derived"),
            ))
            pipeline = self.pipeline(store)
            results = [
                pipeline.run_macro(date_bucket=DATE),
                pipeline.run_industry("semiconductors", DATE),
                pipeline.run_company("2330", DATE),
            ]
            writer = GraphWriter(graph)
            graph_ids = [writer.write(result).score_node_id for result in results]

        with SQLiteStore(self.target) as store, SQLiteGraphStore(self.target, auto_migrate=False) as graph:
            scores = ScoreRepository(store)
            signals = SignalRepository(store)
            for case, result, node_id in zip(cases, results, graph_ids, strict=True):
                layer, entity_id, data_class, status, age, total, source_date, day_type = case
                with self.subTest(layer=layer):
                    ids = sorted(result.evidence_signal_ids)
                    self.assertEqual(len(ids), total)
                    for signal_id in ids:
                        record = signals.get(signal_id)
                        self.assertIsNotNone(record)
                        self.assertEqual(record.date_bucket, DATE)
                        self.assertDictEqual(
                            {key: record.metadata[key] for key in (
                                "freshness_status", "freshness_age", "data_class",
                                "source_date", "requested_date", "day_type",
                            )},
                            {"freshness_status": status, "freshness_age": age,
                             "data_class": data_class, "source_date": source_date,
                             "requested_date": DATE, "day_type": day_type},
                        )

                    counts = {s: (total if s == status else 0)
                              for s in ("FRESH", "STALE", "EXPIRED", "UNAVAILABLE")}
                    expected = {
                        "status": status,
                        "counts": counts,
                        "total": total,
                        "by_data_class": {data_class: {
                            "status": status, "counts": counts, "total": total, "oldest_age": age,
                        }},
                        "non_fresh_signal_ids": {} if status == "FRESH" else {status: ids},
                        "policy": "phase3.freshness:FRESHNESS_POLICY",
                    }
                    self.assertEqual(result.input_bundle.freshness, expected)
                    snapshot = scores.latest(layer, layer, entity_id)
                    self.assertIsNotNone(snapshot)
                    self.assertEqual(snapshot.snapshot_id, result.snapshot_id)
                    self.assertEqual(sorted(snapshot.breakdown["evidence_signal_ids"]), ids)
                    self.assertEqual(snapshot.breakdown["freshness"], expected)
                    breakdown = ScoreBreakdown.from_dict(snapshot.breakdown)
                    self.assertEqual(breakdown.freshness, expected)
                    self.assertEqual(is_usable(breakdown.freshness), status != "EXPIRED")
                    if layer == "macro":
                        rates = result.input_bundle.dimensions["rates"]
                        source = signals.get(rates.value_signal_ids["yield_spread_pp"])
                        self.assertEqual((source.signal_type, source.value, source.unit), ("yield_spread", 0.32, "pp"))
                        self.assertEqual(source.metadata["column"], "yield_spread")
                        self.assertIn(source.signal_id, expected["non_fresh_signal_ids"]["STALE"])
                        rates_breakdown = next(dim for dim in breakdown.dimensions if dim.name == "rates")
                        spread = next(factor for factor in rates_breakdown.factors if factor.name == "yield_curve")
                        self.assertEqual((spread.raw_value, spread.raw_unit, spread.sub_score, spread.signed_score),
                                         (source.value, "pp", -20.0, -10.0))
                        self.assertAlmostEqual(snapshot.score, 0.4)
                    if layer == "industry":
                        self.assertIn(("rs_rating", 70.0), {
                            (factor.name, factor.raw_value)
                            for dim in breakdown.dimensions for factor in dim.factors
                        })

                    explanation = explain_score(breakdown)
                    self.assertEqual(explanation["freshness"], expected)
                    if status == "FRESH":
                        self.assertNotIn("⚠", explanation["summary_zh"])
                    else:
                        self.assertIn(f"（{status}）", explanation["summary_zh"])
                    graph_explanation = explain_graph_score(graph, node_id)
                    self.assertTrue(graph_explanation.present)
                    metadata = graph_explanation.to_dict()["score_metadata"]["metadata"]
                    self.assertEqual(metadata["snapshot_id"], snapshot.snapshot_id)
                    self.assertEqual(metadata["freshness"], expected)

    def test_unavailable_and_legacy_inputs_with_superseded_expired_signal(self) -> None:
        self.seed()
        with SQLiteStore(self.target) as store:
            signals = SignalRepository(store)
            macro_records = {row.signal_type: row for row in signals.query(entity_type="macro")}
            vix = macro_records["vix"]
            spread = macro_records["yield_spread"]
            signals.upsert_many([
                replace(vix, signal_id="older-expired-vix", value=42.0,
                        timestamp="2026-11-30T00:00:00Z",
                        metadata=freshness_metadata("2026-11-30", DATE, "macro_daily")),
                replace(vix, signal_id="legacy-pmi", signal_type="pmi", value=51.2,
                        metadata={}),
                replace(vix, signal_id="unavailable-gdp", signal_type="gdp_yoy", value=0.0,
                        metadata=freshness_metadata(None, DATE, "macro_daily")),
                replace(spread, signal_id="older-expired-spread", signal_type="yield_spread_pp", value=1.5,
                        timestamp="2026-11-30T00:00:00Z",
                        metadata=freshness_metadata("2026-11-30", DATE, "macro_daily")),
            ])
            result = self.pipeline(store).run_macro(date_bucket=DATE)
            self.assertEqual(result.input_bundle.dimensions["liquidity"].values["vix"], 18.4)
            self.assertIn("older-expired-vix", result.evidence_signal_ids)
            self.assertIn("older-expired-spread", result.evidence_signal_ids)
            self.assertEqual(result.input_bundle.dimensions["rates"].value_signal_ids,
                             {"yield_spread_pp": spread.signal_id})
            snapshot = ScoreRepository(store).latest("macro", "macro", "global")
            self.assertIsNotNone(snapshot)
            breakdown = ScoreBreakdown.from_dict(snapshot.breakdown)
            summary = breakdown.freshness
            self.assertEqual(summary["status"], "UNAVAILABLE")
            self.assertEqual(summary["counts"], {"FRESH": 0, "STALE": 3, "EXPIRED": 0, "UNAVAILABLE": 1})
            self.assertEqual(summary["untagged"], 1)
            self.assertEqual(summary["non_fresh_signal_ids"]["UNAVAILABLE"], ["unavailable-gdp"])
            self.assertIn(spread.signal_id, summary["non_fresh_signal_ids"]["STALE"])
            self.assertFalse(is_usable(summary))
            self.assertIn("（UNAVAILABLE）", explain_score(breakdown)["summary_zh"])

    def test_as_of_before_first_source_row_produces_empty_bundle(self) -> None:
        seed = self.seed(requested_date="2026-09-28")
        self.assertEqual(seed["total"], 0)
        self.assertEqual(seed["SEEDED_COUNT"], 0)
        self.assertEqual(seed["SOURCE_COUNT_TOTAL"], 0)
        self.assertEqual(seed["REJECTED_COUNT_TOTAL"], 0)
        self.assertEqual(seed["resolved_dates"], {
            "macro_date": None, "company_date": None, "institutional_date": None,
        })
        # The canonical store runs MigrationManager even when the bridge had no rows.
        with SQLiteGraphStore(self.target), SQLiteStore(self.target) as store:
            result = self.pipeline(store).run_macro(date_bucket="2026-09-28")
            self.assertEqual(result.evidence_signal_ids, ())
            self.assertEqual(result.input_bundle.freshness, {})
            self.assertEqual(result.score.breakdown.freshness, {})
            self.assertTrue(result.warnings)
            rates = next(dim for dim in result.score.breakdown.dimensions if dim.name == "rates")
            spread = next(factor for factor in rates.factors if factor.name == "yield_curve")
            self.assertEqual((spread.raw_value, spread.raw_unit), (1.0, "pp"))

    def test_as_of_includes_rows_on_cutoff_and_excludes_later_buckets(self) -> None:
        cutoff = "2026-09-29"
        seed = self.seed(requested_date=cutoff, macro_date="")
        self.assertEqual(seed["resolved_dates"], {
            "macro_date": None, "company_date": None, "institutional_date": cutoff,
        })
        self.assertEqual(seed["SOURCE_COUNT"], {
            "macro": 0, "company": 0, "institutional": 1, "industry_aggregate": 1,
        })
        self.assertEqual(seed["SEEDED_COUNT"], 4)
        self.assertEqual(seed["REJECTED_COUNT_TOTAL"], 0)
        with SQLiteStore(self.target) as store:
            records = SignalRepository(store).query(date_bucket=cutoff)
            self.assertEqual(len(records), 4)
            self.assertEqual({record.metadata["source_date"] for record in records}, {cutoff})

    def test_as_of_rejects_explicit_source_dates_after_cutoff(self) -> None:
        for field in ("macro_date", "company_date", "institutional_date"):
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, "as-of cutoff"):
                    self.seed(**{field: "2026-12-09"})
        self.assertFalse(self.target.exists())

    def test_industry_flow_requires_pre_normalized_inputs(self) -> None:
        self.seed()
        industry = "semiconductors"
        with SQLiteStore(self.target) as store:
            signals = SignalRepository(store)
            raw = {row.signal_type: row for row in signals.query(entity_type="industry", entity_id=industry)}
            self.assertEqual({name: row.value for name, row in raw.items()}, {"foreign_net": 1300.0, "prop_net": 370.0})
            for row in raw.values():
                self.assertEqual(row.metadata["source_date"], "2026-09-30")
                self.assertEqual(row.metadata["requested_date"], DATE)
                self.assertEqual(row.metadata["rows_found"], 2)
                self.assertEqual(row.metadata["freshness_status"], "EXPIRED")
            pipeline = self.pipeline(store)
            raw_only = pipeline.run_industry(industry, DATE)
            self.assertEqual(raw_only.input_bundle.dimensions["capital_flow"].values, {})
            self.assertEqual(raw_only.evidence_signal_ids, ())
            self.assertTrue(any("dimension capital_flow has no signals" in warning for warning in raw_only.warnings))

            # Supply explicit z-scores as a scorer contract fixture.
            for investor, zscore in (("foreign_net", 1.5), ("prop_net", -0.5)):
                signal_type = f"{investor}_industry_total"
                signals.upsert(SignalRecord(
                    signal_id=signal_type, entity_type="industry", entity_id=industry,
                    signal_type=signal_type, value=zscore, unit="zscore", direction="neutral",
                    timestamp="2026-12-04T00:00:00Z", date_bucket=DATE,
                    source_id="flow-zscore-fixture", source_type="fixture", ref="history-fixture.db",
                    metadata=freshness_metadata("2026-12-04", DATE, "industry_derived"),
                ))
            normalized = pipeline.run_industry(industry, DATE)
            self.assertEqual(normalized.input_bundle.dimensions["capital_flow"].value_signal_ids,
                             {name: name for name in ("foreign_net_industry_total", "prop_net_industry_total")})

        with SQLiteStore(self.target) as store:
            snapshot, raw_snapshot = ScoreRepository(store).history("industry", "industry", industry)
            self.assertEqual(snapshot.snapshot_id, normalized.snapshot_id)
            self.assertEqual(raw_snapshot.snapshot_id, raw_only.snapshot_id)
            self.assertEqual(raw_snapshot.breakdown["freshness"], {})
            raw_flow = next(dim for dim in raw_snapshot.breakdown["dimensions"] if dim["name"] == "capital_flow")
            self.assertEqual(raw_flow["factors"], [])
            flow = next(dim for dim in snapshot.breakdown["dimensions"] if dim["name"] == "capital_flow")
            self.assertEqual({f["name"]: (f["raw_value"], f["raw_unit"], f["sub_score"], f["signed_score"])
                              for f in flow["factors"]}, {
                "foreign_net_industry_total": (1.5, "zscore", 45.0, 22.5),
                "prop_net_industry_total": (-0.5, "zscore", -15.0, -7.5),
            })
            self.assertEqual(snapshot.score, 2.25)
            self.assertEqual(set(snapshot.breakdown["evidence_signal_ids"]),
                             {"foreign_net_industry_total", "prop_net_industry_total"})
            freshness = snapshot.breakdown["freshness"]
            self.assertEqual(freshness["status"], "FRESH")
            self.assertEqual(freshness["total"], 2)
            self.assertEqual(freshness["by_data_class"]["industry_derived"]["oldest_age"], 4)
