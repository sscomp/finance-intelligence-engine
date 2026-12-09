"""Synthetic fixture acceptance tests. Dates below are not a TWSE calendar."""
from dataclasses import replace
from datetime import date, datetime, timedelta
from hashlib import sha256
from math import sqrt
from statistics import mean, stdev
import unittest

from normalization import (
    ACTORS, DEALER, FOREIGN, SOURCE_VARIANT, TAIPEI, TRUST,
    Calendar, Observation, Roster, Session, normalize,
)

TOTALS = {"A": (400, -100), "B": (200, 300), "C": (0, 100), "D": (-200, -300)}
CONTRIBUTIONS = {
    "A": (20.1246117975, -6.7082039325, 13.416407865, 2.01246117975),
    "B": (6.7082039325, 20.1246117975, 26.832815730, 4.02492235950),
    "C": (-6.7082039325, 6.7082039325, 0, 0),
    "D": (-20.1246117975, -20.1246117975, -40.249223595, -6.03738353925),
}


def local(day: int, hour: int) -> datetime:
    return datetime(2026, 9, day, hour, tzinfo=TAIPEI)


START = local(1, 0).date()
END = local(28, 0).date()
NOON = local(29, 12)
SESSIONS = tuple(
    Session(local(day, 0).date(), local(day, 18), True)
    for day in range(1, 29) if local(day, 0).weekday() < 5
)


def observation(day: date, code: str, actor: str, shares: int) -> Observation:
    source_key = f"synthetic/{day}/{code}/{actor}/1"
    released_at = local(day.day, 18)
    return Observation(
        day, code, actor, shares, "shares", "daily", SOURCE_VARIANT, True,
        released_at, released_at, 1, source_key, sha256(f"{source_key}/{shares}".encode()).hexdigest(),
    )


def fixture(totals=TOTALS):
    members = {industry: tuple(f"{industry}{i}" for i in range(1, 4)) for industry in totals}
    roster = Roster("synthetic-map-v1", "synthetic TWSE-listed equities", START,
                    local(1, 0) - timedelta(days=1), members)
    calendar = Calendar("synthetic-weekdays-v1", SESSIONS)
    rows = [
        observation(
            session.day, code, actor, totals[industry][actor_index]
            if session.day == END and code == codes[0] else 0
        )
        for industry, codes in members.items()
        for session in SESSIONS
        for code in codes
        for actor_index, actor in enumerate(ACTORS)
    ]
    return rows, calendar, roster


def flows(result):
    return {item.industry: {flow.actor: flow for flow in item.flows} for item in result.output}


def z_against(value, reference):
    average = sum(reference) / len(reference)
    sigma = sqrt(sum((x - average) ** 2 for x in reference) / len(reference))
    return (value - average) / sigma


class CandidateNormalizationTests(unittest.TestCase):
    def setUp(self):
        self.rows, self.calendar, self.roster = fixture()
        self.a1 = next(row for row in self.rows if (row.day, row.code, row.actor) == (END, "A1", FOREIGN))

    def run_candidate(self, rows=None, calendar=None, roster=None, decision=NOON, requested=None):
        return normalize(
            self.rows if rows is None else rows, self.calendar if calendar is None else calendar,
            self.roster if roster is None else roster, decision, requested,
        )

    def replace_row(self, target, replacement):
        return [replacement if row == target else row for row in self.rows]

    def revise_a1(self, shares, revision, known_at):
        source_key = f"{self.a1.source_key}/revision-{revision}"
        return replace(
            self.a1, revision=revision, net_shares=shares, published_at=known_at, first_known_at=known_at,
            source_key=source_key, source_hash=sha256(f"{source_key}/{shares}".encode()).hexdigest(),
        )

    def assert_close(self, actual, expected):
        self.assertAlmostEqual(actual, expected, delta=1e-9)

    def test_memo_raw_fixture_and_independent_scorer_arithmetic(self):
        result = self.run_candidate()
        self.assertEqual(result.issues, ())
        self.assertEqual(result.sessions, tuple(s.day for s in SESSIONS))
        self.assertEqual((result.sessions[0], result.sessions[-1]), (START, END))
        self.assertEqual((result.active_count, result.required_count, result.eligible), (4, 4, tuple(TOTALS)))
        self.assertEqual(len(result.evidence), 480)
        reference = {ref.actor: ref for ref in result.references}
        for actor, average in ((FOREIGN, 100), (TRUST, 0)):
            self.assertEqual(reference[actor].mean, average)
            self.assert_close(reference[actor].sigma, sqrt(50_000))
        for industry, actor_flows in flows(result).items():
            with self.subTest(industry=industry):
                self.assertEqual(tuple(flow.total_shares for flow in actor_flows.values()), TOTALS[industry])
                signed = []
                for index, actor in enumerate(ACTORS):
                    value = TOTALS[industry][index]
                    expected_z = z_against(value, [pair[index] for pair in TOTALS.values()])
                    self.assert_close(actor_flows[actor].z, expected_z)
                    signed.append(max(-100, min(100, 30 * actor_flows[actor].z)) * 0.5)
                expected = CONTRIBUTIONS[industry]
                for actual, target in zip((*signed, sum(signed), sum(signed) * 0.15), expected):
                    self.assert_close(actual, target)
        for coverage in result.coverage:
            self.assertEqual(coverage.members, self.roster.active_members[coverage.industry])
            self.assertEqual((coverage.expected_pairs, coverage.valid_pairs, coverage.issues), (60, 60, ()))

    def test_input_order_repeat_and_requested_output_are_deterministic(self):
        baseline = self.run_candidate()
        reverse_map = replace(self.roster, active_members={
            name: tuple(reversed(self.roster.active_members[name])) for name in reversed(TOTALS)
        })
        reversed_calendar = replace(self.calendar, sessions=SESSIONS[::-1])
        self.assertEqual(baseline, self.run_candidate())
        self.assertEqual(baseline, self.run_candidate(reversed(self.rows), reversed_calendar, reverse_map))
        single = self.run_candidate(requested=["A"])
        self.assertEqual(single, replace(baseline, output=baseline.output[:1]))
        self.assertEqual(self.run_candidate(requested=["Z"]).issues, ("requested_industry_outside_roster",))

    def test_latest_known_revision_and_outside_window_rows(self):
        revised = self.revise_a1(600, 2, local(29, 13))
        earlier = replace(self.a1, day=START - timedelta(days=1), net_shares=90_000)
        later = observation(local(29, 0).date(), "A1", FOREIGN, 90_000)
        unrelated = observation(END, "Z9", FOREIGN, 90_000)
        extended = [revised, earlier, later, unrelated, *self.rows]
        self.assertEqual(self.run_candidate(extended), self.run_candidate())
        after = self.run_candidate(extended, decision=local(29, 14))
        self.assertEqual(after.sessions[-1], END)
        self.assertEqual([item[FOREIGN].total_shares for item in flows(after).values()], [600, 200, 0, -200])
        self.assertEqual(after.references[1], self.run_candidate().references[1])
        self.assertIn(revised, after.evidence)
        self.assertNotIn(self.a1, after.evidence)

    def test_release_cutoff_and_no_fallback_after_release(self):
        new_day = local(29, 0).date()
        release = local(29, 18)
        calendar = replace(self.calendar, sessions=(*SESSIONS, Session(new_day, release, True)))
        extra = [observation(new_day, code, actor, 0)
                 for codes in self.roster.active_members.values() for code in codes for actor in ACTORS]
        before = self.run_candidate(self.rows + extra, calendar, decision=release - timedelta(seconds=1))
        self.assertEqual(before.sessions[-1], END)
        self.assertTrue(before.output)
        for decision in (release, release + timedelta(seconds=1)):
            after = self.run_candidate(self.rows + extra, calendar, decision=decision)
            self.assertEqual(after.sessions, (*tuple(s.day for s in SESSIONS[1:]), new_day))
            self.assertEqual(after.output, before.output)
        missing = self.run_candidate(calendar=calendar, decision=local(29, 19))
        self.assertEqual(missing.sessions[-1], new_day)
        self.assertEqual(missing.issues, ("insufficient_paired_cohort",))
        self.assertFalse(missing.output)

    def test_incomplete_duplicate_and_unreleased_calendar_sessions(self):
        recent = replace(SESSIONS[-1], completed=False)
        for sessions, issue in (
            (SESSIONS[:-1], "incomplete_session_window"),
            ((*SESSIONS[:-1], recent), "incomplete_session_window"),
            ((*SESSIONS, SESSIONS[-1]), "invalid_calendar"),
        ):
            with self.subTest(issue=issue, sessions=len(sessions)):
                result = self.run_candidate(calendar=replace(self.calendar, sessions=sessions))
                self.assertEqual(result.issues, (issue,))
                self.assertFalse(result.output)
        with self.assertRaisesRegex(ValueError, "UTC offset"):
            self.run_candidate(decision=NOON.replace(tzinfo=None))

    def test_rollup_is_rejected_even_with_valid_daily_rows(self):
        for row in (replace(self.a1, cadence="rolling"), replace(self.a1, variant="unknown")):
            with self.subTest(cadence=row.cadence, variant=row.variant):
                result = self.run_candidate([*self.rows, row])
                self.assertEqual(result.issues, ("mixed_or_unverified_source:2026-09-28/A1",))
                self.assertFalse(result.output)

    def test_ambiguous_prop_field_blocks_mapping_and_dealer_stays_distinct(self):
        trust = next(row for row in self.rows if row.actor == TRUST)
        dealer = replace(trust, actor=DEALER, net_shares=900_000)
        baseline = self.run_candidate()
        self.assertEqual(baseline, self.run_candidate([*self.rows, dealer]))
        substituted = self.run_candidate(self.replace_row(trust, dealer))
        self.assertEqual(substituted.issues, ("insufficient_paired_cohort",))
        self.assertNotIn("A", substituted.eligible)
        blocked = self.run_candidate(self.replace_row(trust, replace(trust, actor="prop_net")))
        self.assertEqual(blocked.issues, ("actor_mapping_blocked:2026-09-01/A1/prop_net",))
        self.assertFalse(blocked.output)

    def test_unusable_daily_records_exclude_the_affected_industry(self):
        for changes, issue in (
            ({"unit": "lots"}, "unverified_share_unit"),
            ({"unit": "zhang"}, "unverified_share_unit"),
            ({"unit": ""}, "unverified_share_unit"),
            ({"net_shares": 0, "validated": False}, "invalid_signed_shares"),
            ({"net_shares": None}, "invalid_signed_shares"),
            ({"net_shares": "400"}, "invalid_signed_shares"),
            ({"net_shares": True}, "invalid_signed_shares"),
            ({"net_shares": float("nan")}, "invalid_signed_shares"),
            ({"net_shares": float("inf")}, "invalid_signed_shares"),
            ({"published_at": self.a1.first_known_at + timedelta(seconds=1)}, "invalid_availability_or_lineage"),
            ({"first_known_at": self.a1.first_known_at.replace(tzinfo=None)}, "invalid_availability_or_lineage"),
            ({"source_hash": ""}, "invalid_availability_or_lineage"),
            ({"first_known_at": local(29, 13)}, ":missing"),
        ):
            with self.subTest(changes=changes):
                result = self.run_candidate(self.replace_row(self.a1, replace(self.a1, **changes)))
                self.assertEqual(result.eligible, ("B", "C", "D"))
                self.assertEqual(result.coverage[0].valid_pairs, 59)
                self.assertIn(issue, result.coverage[0].issues[0])
                self.assertEqual(result.issues, ("insufficient_paired_cohort",))
                self.assertFalse(result.output)

    def test_known_invalid_revision_does_not_fall_back_to_valid_prior(self):
        revised = replace(self.revise_a1(600, 2, local(29, 11)), validated=False)
        result = self.run_candidate([*self.rows, revised])
        self.assertNotIn("A", result.eligible)
        self.assertFalse(result.output)

    def test_same_revision_duplicates_and_inconsistent_lineage_are_rejected(self):
        for duplicate in (self.a1, replace(self.a1, net_shares=600)):
            result = self.run_candidate([*self.rows, duplicate])
            self.assertIn("duplicate_observation", result.coverage[0].issues[0])
            self.assertFalse(result.output)
        early = self.revise_a1(600, 2, local(28, 17))
        result = self.run_candidate([*self.rows, early])
        self.assertIn("inconsistent_revision_order", result.coverage[0].issues[0])
        self.assertFalse(result.output)

    def test_roster_deduplication_overlap_and_point_in_time(self):
        members = dict(self.roster.active_members)
        duplicate = replace(self.roster, active_members={**members, "A": (*members["A"], "A1")})
        self.assertEqual(self.run_candidate(roster=duplicate), self.run_candidate())
        shared = replace(self.roster, active_members={**members, "D": ("D1", "D2", "A1")})
        result = self.run_candidate(roster=shared)
        shared_totals = flows(result)
        self.assertEqual(tuple(flow.total_shares for flow in shared_totals["A"].values()), (400, -100))
        self.assertEqual(tuple(flow.total_shares for flow in shared_totals["D"].values()), (200, -400))
        for late in (replace(shared, known_at=local(1, 1)), replace(shared, effective_on=local(2, 0).date())):
            result = self.run_candidate(roster=late)
            self.assertEqual(result.issues, ("roster_unavailable_at_window_start",))
            self.assertFalse(result.output)

    def test_minimum_members_and_coverage_threshold_edges(self):
        members = dict(self.roster.active_members)
        two_codes = self.run_candidate(roster=replace(self.roster, active_members={**members, "D": ("D1", "D2")}))
        self.assertEqual(two_codes.coverage[-1].issues, ("insufficient_members",))
        self.assertFalse(two_codes.output)
        for extra_groups, required, passes in (("E", 4, True), ("EF", 5, False), ("EFGH", 7, False)):
            with self.subTest(extra_groups=extra_groups):
                roster = replace(self.roster, active_members={
                    **members, **{group: (f"{group}1", f"{group}2", f"{group}3") for group in extra_groups}
                })
                result = self.run_candidate(roster=roster)
                self.assertEqual(result.required_count, required)
                self.assertEqual(result.active_count, len(members) + len(extra_groups))
                self.assertEqual(result.eligible, tuple(TOTALS))
                self.assertIs(bool(result.output), passes)
                if passes:
                    self.assertEqual(tuple(flows(result)), result.eligible)

    def test_eight_industries_threshold_and_population_z_bound(self):
        totals = {group: (0, 0) for group in "ABCDEFG"}
        totals["A"] = (8, -8)
        rows, calendar, roster = fixture(totals)
        roster = replace(roster, active_members={**roster.active_members, "H": ("H1", "H2", "H3")})
        seven = normalize(rows, calendar, roster, NOON)
        self.assertEqual((seven.required_count, len(seven.output)), (7, 7))
        eight = normalize(*fixture({**totals, "H": (0, 0)}), NOON)
        self.assertEqual(len(eight.output), 8)
        self.assert_close(flows(eight)["A"][FOREIGN].z, sqrt(7))
        self.assert_close(flows(eight)["A"][TRUST].z, -sqrt(7))

    def test_mismatched_actor_cohorts_cannot_be_combined(self):
        rows, calendar, roster = fixture({**TOTALS, "E": (50, 20)})
        without_two = [row for row in rows if (row.day, row.code, row.actor) not in
                       {(END, "D1", FOREIGN), (END, "E1", TRUST)}]
        result = normalize(without_two, calendar, roster, NOON)
        self.assertEqual(result.eligible, ("A", "B", "C"))
        self.assertEqual(result.issues, ("insufficient_paired_cohort",))
        self.assertFalse(result.output)
        self.assertFalse(result.references)

    def test_observed_zero_z_is_valid_and_bad_dispersion_suppresses_both_legs(self):
        totals = {group: (value, TOTALS[group][1]) for group, value in zip(TOTALS, (3, 2, 2, 1))}
        rows, calendar, roster = fixture(totals)
        result = normalize(rows, calendar, roster, NOON)
        for group in ("B", "C"):
            self.assertEqual(flows(result)[group][FOREIGN].z, 0)
        for index, values in ((0, (3, 3, 3, 3)), (1, (0, 0, 0, 0)), (0, (10**400, 1, 0, -1))):
            changed = {g: (v, TOTALS[g][1]) if index == 0 else (TOTALS[g][0], v)
                       for g, v in zip(TOTALS, values)}
            columns = normalize(*fixture(changed), NOON)
            self.assertEqual(columns.eligible, tuple(TOTALS))
            self.assertEqual(columns.issues, (f"invalid_dispersion:{ACTORS[index]}",))
            self.assertFalse(columns.references)
            self.assertFalse(columns.output)

    def test_outlier_and_incomplete_cohort_change_reference(self):
        outlier = normalize(*fixture({**TOTALS, "D": (1800, -300)}), NOON)
        self.assertEqual(outlier.references[0].mean, 600)
        self.assert_close(outlier.references[0].sigma, sqrt(500_000))
        self.assert_close(flows(outlier)["A"][FOREIGN].z, -0.282842712474619)
        self.assert_close(z_against(400, (400, 200, 0)), 1.224744871391589)
        without_d = self.run_candidate(row for row in self.rows if not row.code.startswith("D"))
        self.assertEqual(without_d.eligible, ("A", "B", "C"))
        self.assertFalse(without_d.output)

    def test_synthetic_timeseries_scale_and_sample_comparisons(self):
        baseline = self.run_candidate()
        a = flows(baseline)["A"][FOREIGN]
        b = flows(baseline)["B"][FOREIGN]
        self.assertGreater(a.z, b.z)
        prior = (300, 400, 500, 600)  # Hypothetical disjoint historical windows.
        self.assertEqual(mean(prior), 450)
        self.assert_close(z_against(a.total_shares, prior), -0.447213595499958)
        volumes = (20_000, 4_000, 4_000, 20_000)  # Hypothetical matched traded shares.
        ratios = tuple(pair[0] / volume for pair, volume in zip(TOTALS.values(), volumes))
        self.assertEqual(ratios, (0.02, 0.05, 0.0, -0.01))
        self.assert_close(z_against(ratios[0], ratios), 0.218217890235992)
        self.assert_close(z_against(ratios[1], ratios), 1.527525231651947)
        share_vector = tuple(pair[0] for pair in TOTALS.values())
        self.assert_close(z_against(0.4, [value / 1000 for value in share_vector]), a.z)
        sample_score = sum(
            15 * (pair[0] - mean(pair)) / stdev(pair)
            for pair in zip(*TOTALS.values())
        )
        self.assert_close(sample_score, 11.61895003862225)
        self.assert_close(sample_score * 0.15, 1.7428425057933375)

    def test_large_common_integer_offset_preserves_relative_flows(self):
        offset = 10**30
        shifted = normalize(*fixture({g: (pair[0] + offset, pair[1]) for g, pair in TOTALS.items()}), NOON)
        self.assertTrue(shifted.output)
        self.assertEqual([g[FOREIGN].z for g in flows(shifted).values()],
                         [g[FOREIGN].z for g in flows(self.run_candidate()).values()])


if __name__ == "__main__":
    unittest.main()
