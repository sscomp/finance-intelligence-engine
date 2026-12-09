"""Offline checks with synthetic observations and a static config audit."""
from dataclasses import fields, replace
from datetime import datetime, timedelta
import json
from math import sqrt
from pathlib import Path
import unittest

from experimental.phase1d_industry_flow.normalization import FOREIGN, TRUST
from experimental.phase1e_industry_flow.test_selection import NOON, fixture
from experimental.phase1f_industry_flow.shadow import (
    Attestations,
    Instrument,
    RosterPolicy,
    audit_roster,
    evaluate_shadow,
)
from phase3.datamodel.signals import Signal, SignalSource
from phase3.pipeline.input_builder import InputBuilder
from phase3.scoring.industry import IndustryScorer


class ShadowTests(unittest.TestCase):
    def setUp(self):
        self.rows, self.calendar, self.roster = fixture()
        self.attestations = Attestations(**{
            field.name: f"synthetic/{field.name}" for field in fields(Attestations)
        })

    def evaluate(self, **changes):
        roster = changes.get("roster", self.roster)
        instruments = {
            code: Instrument("TWSE", "equity", f"synthetic/listing/{code}")
            for codes in roster.active_members.values() for code in codes
        }
        inputs = dict(
            observations=self.rows, calendar=self.calendar, roster=roster, decision_at=NOON,
            policy=RosterPolicy(roster.scope, "synthetic/owner-decision",
                                frozenset({("TWSE", "equity")}), {}),
            instruments=instruments, attestations=self.attestations, synthetic_replay=True,
        )
        return evaluate_shadow(**(inputs | changes))

    def test_requires_explicit_synthetic_replay(self):
        policy = RosterPolicy(
            self.roster.scope, "synthetic/owner-decision", frozenset({("TWSE", "equity")}), {},
        )
        instruments = {
            code: Instrument("TWSE", "equity", "synthetic/listing")
            for members in self.roster.active_members.values() for code in members
        }
        for opt_in in ({}, {"synthetic_replay": False}, {"synthetic_replay": "true"},
                       {"synthetic_replay": 1}):
            with self.subTest(opt_in=opt_in):
                result = evaluate_shadow(
                    observations=self.rows, calendar=self.calendar, roster=self.roster,
                    decision_at=NOON, policy=policy, instruments=instruments,
                    attestations=self.attestations, **opt_in,
                )
                self.assertEqual(result.issues, ("synthetic_replay_required",))
                self.assertIsNone(result.selection)
                self.assertIsNone(result.normalization)

    def test_current_config_duplicate_and_overlaps_are_visible(self):
        config_path = Path(__file__).resolve().parents[2] / "industry_config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        members = {group: tuple(info["supply_chain"].values()) for group, info in config.items()}
        audit = audit_roster(members)
        self.assertEqual(audit.duplicates, (("高股息", "00919"),))
        self.assertEqual(len(audit.overlaps), 15)
        self.assertEqual(sum(len(codes) for codes in members.values()), 101)
        self.assertEqual(sum(len(set(codes)) for codes in members.values()), 100)
        self.assertEqual(len({code for codes in members.values() for code in codes}), 85)

        result = self.evaluate(
            roster=replace(self.roster, active_members=members),
            policy=None, attestations=Attestations(), observations=(),
        )
        self.assertIn("duplicate_roster_member:高股息/00919", result.issues)
        self.assertIn("missing_roster_eligibility_policy", result.issues)
        self.assertEqual(sum(issue.startswith("unresolved_roster_overlap:") for issue in result.issues), 15)
        self.assertIsNone(result.normalization)

    def test_exact_approved_overlap_and_eligible_etf_are_retained(self):
        roster = replace(self.roster, active_members=self.roster.active_members | {"D": ("D1", "D2", "A1")})
        self.assertIn("unresolved_roster_overlap:A1",
                      self.evaluate(roster=roster).issues)
        policy = RosterPolicy(roster.scope, "synthetic/ETF-and-overlap-decision",
                              frozenset({("TWSE", "equity"), ("TWSE", "etf")}),
                              {"A1": frozenset({"A", "D"})})
        instruments = {
            code: Instrument("TWSE", "etf" if code == "A1" else "equity", "synthetic/listing")
            for codes in roster.active_members.values() for code in codes
        }
        no_etfs = replace(policy, eligible_segments=frozenset({("TWSE", "equity")}))
        denied = self.evaluate(roster=roster, policy=no_etfs, instruments=instruments)
        self.assertEqual(denied.issues, ("instrument_outside_eligible_scope:A1",))
        absent = self.evaluate(roster=roster, policy=policy, instruments=instruments | {
            "A1": Instrument("TWSE", "etf", ""),
        })
        self.assertEqual(absent.issues, ("missing_instrument_eligibility:A1",))
        malformed = self.evaluate(roster=roster, policy=policy, instruments=instruments | {
            "A1": Instrument("", "etf", "synthetic/listing"),
        })
        self.assertEqual(malformed.issues, ("invalid_instrument_eligibility:A1",))
        accepted = self.evaluate(roster=roster, policy=policy, instruments=instruments)
        self.assertEqual(accepted.issues, ())
        totals = {item.industry: {flow.actor: flow.total_shares for flow in item.flows}
                  for item in accepted.normalization.output}
        self.assertEqual(totals["A"], {FOREIGN: 400, TRUST: -100})
        self.assertEqual(totals["D"], {FOREIGN: 200, TRUST: -400})

    def test_required_attestations_and_ambiguous_rows_block(self):
        result = self.evaluate(attestations=replace(self.attestations, actor_components=""))
        self.assertEqual(result.issues, ("missing_attestation:actor_components",))
        self.assertIsNone(result.selection)
        malformed = (
            ("unknown_cadence", {"cadence": "unknown"}),
            ("unattested_actor", {"actor": "prop_net"}),
            ("unverified_source_variant", {"variant": ""}),
            ("unverified_share_unit", {"unit": "zhang"}),
            ("invalid_availability", {"first_known_at": datetime(2026, 9, 1)}),
        )
        for reason, change in malformed:
            with self.subTest(reason=reason):
                result = self.evaluate(observations=[*self.rows, replace(self.rows[0], **change)])
                self.assertEqual(len(result.issues), 1)
                self.assertTrue(result.issues[0].startswith(reason + ":"))
                self.assertIsNone(result.normalization)
        self.assertEqual(self.evaluate(observations=[("2026-09-12", 25)]).issues,
                         ("untyped_observation",))

    def test_malformed_roster_and_temporal_boundaries_withhold_output(self):
        members = self.roster.active_members | {"A": (" A1", "A2", "A3")}
        invalid = self.evaluate(roster=replace(self.roster, active_members=members))
        self.assertEqual(invalid.issues, ("invalid_roster_members:A",))
        late_roster = replace(self.roster, known_at=self.roster.known_at + timedelta(seconds=1))
        late = self.evaluate(roster=late_roster)
        self.assertEqual(late.issues, ("roster_unavailable_at_window_start",))
        self.assertFalse(late.normalization.output)
        sessions = self.calendar.sessions
        incomplete = replace(self.calendar, sessions=(*sessions[:-1], replace(sessions[-1], completed=False)))
        unreleased = self.evaluate(calendar=incomplete)
        self.assertEqual(unreleased.issues, ("incomplete_session_window",))
        self.assertFalse(unreleased.normalization.output)

    def test_rolling_and_later_known_rows_are_audited(self):
        row = self.rows[0]
        rolling = replace(row, cadence="rolling")
        late = replace(row, revision=2, first_known_at=NOON + timedelta(hours=1))
        result = self.evaluate(observations=[*self.rows, rolling, late])
        self.assertEqual(result.normalization, self.evaluate().normalization)
        self.assertEqual(len(result.selection.excluded_rolling), 1)
        self.assertEqual(len(result.selection.excluded_later_known_daily), 1)
        rolling_only = self.evaluate(observations=[rolling])
        self.assertEqual(rolling_only.issues, ("insufficient_paired_cohort",))
        self.assertEqual(rolling_only.selection.daily, ())
        self.assertEqual(rolling_only.normalization.output, ())

    def test_candidate_pair_reaches_existing_builder_and_scorer_in_memory(self):
        result = self.evaluate(requested=("A",)).normalization
        self.assertEqual((len(result.sessions), result.active_count, result.required_count), (20, 4, 4))
        self.assertEqual(len(result.evidence), 480)
        self.assertEqual([c.valid_pairs for c in result.coverage], [60] * 4)
        self.assertEqual([item.industry for item in result.output], ["A"])
        keys = {FOREIGN: "foreign_net_industry_total", TRUST: "prop_net_industry_total"}
        source = SignalSource(source_id="synthetic-shadow", source_type="fixture", ref="fixture")
        signals = [
            Signal(signal_id=keys[flow.actor], entity_type="industry", entity_id="A",
                   signal_type=keys[flow.actor], value=flow.z, unit="zscore",
                   direction="neutral", timestamp=NOON, source=source,
                   date_bucket=NOON.date().isoformat())
            for flow in result.output[0].flows
        ]
        bundle = InputBuilder().build_industry(signals, "A", NOON.date().isoformat())
        dimension = IndustryScorer(as_of=NOON).compute_dimension(
            "capital_flow", bundle.dimensions["capital_flow"].values, {},
        )
        self.assertEqual(len(dimension.factors), 2)
        self.assertAlmostEqual(dimension.score * 0.15, 2.01246117975, places=9)

    def test_population_z_is_unclipped_at_thirteen_industries(self):
        totals = {"A": (400, -100)} | {f"B{index:02d}": (0, 0) for index in range(12)}
        rows, calendar, roster = fixture(totals)
        result = self.evaluate(observations=rows, calendar=calendar, roster=roster, requested=("A",))
        self.assertEqual(result.issues, ())
        self.assertEqual(result.normalization.required_count, 11)
        foreign, trust = result.normalization.output[0].flows
        self.assertGreater(foreign.z, 100 / 30)
        self.assertAlmostEqual(foreign.z, sqrt(12))
        self.assertAlmostEqual(trust.z, -sqrt(12))
