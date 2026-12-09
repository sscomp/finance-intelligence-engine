"""Offline synthetic checks of the Phase 1E selection and normalization boundary."""
from contextlib import closing
from dataclasses import astuple, replace
from datetime import datetime, timedelta
from hashlib import sha256
from math import sqrt
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import institutional
from experimental.phase1d_industry_flow.normalization import (
    ACTORS, DEALER, FOREIGN, SOURCE_VARIANT, TAIPEI, TRUST,
    Calendar, Observation, Roster, Session, normalize,
)
from experimental.phase1e_industry_flow.selection import select_daily
from phase3.signals.adapters.t86 import T86Adapter


START = datetime(2026, 9, 1, tzinfo=TAIPEI)
NOON = datetime(2026, 9, 29, 12, tzinfo=TAIPEI)
SESSIONS = tuple(
    Session(day.date(), day.replace(hour=18), True)
    for day in (START + timedelta(days=i) for i in range(28))
    if day.weekday() < 5
)
END = SESSIONS[-1].day
TOTALS = {"A": (400, -100), "B": (200, 300), "C": (0, 100), "D": (-200, -300)}


def with_source(row, source_key, **changes):
    return replace(row, source_key=source_key, source_hash=sha256(source_key.encode()).hexdigest(), **changes)


def fetch_fixture_day(session, members, totals):
    raw = []
    for industry, codes in members.items():
        for index, code in enumerate(codes):
            foreign, trust = totals[industry] if session.day == END and index == 0 else (0, 0)
            foreign_dealer = 25 if session.day == END and code == "A1" else 0
            fields = ["0"] * 19
            fields[0] = code
            fields[4] = f"{foreign - foreign_dealer:,}"
            fields[7] = f"{foreign_dealer:,}"
            fields[10] = f"{trust:,}"
            fields[18] = f"{foreign + trust:,}"
            raw.append(fields)
    date = session.day.strftime("%Y%m%d")
    payload = {"stat": "OK", "data": raw}
    with patch.object(institutional, "fetch_json", return_value=payload) as request:
        fetched = institutional.fetch_t86_daily(date)
    request.assert_called_once_with(institutional.T86_URL.format(date=date), timeout=15)
    return fetched


def fixture(totals=TOTALS):
    members = {industry: tuple(f"{industry}{i}" for i in (1, 2, 3)) for industry in totals}
    roster = Roster("fixture-map-v1", "synthetic TWSE equities", START.date(), START, members)
    calendar = Calendar("fixture-weekdays-v1", SESSIONS)
    rows = []
    for session in SESSIONS:
        for code, fields in fetch_fixture_day(session, members, totals).items():
            # The original synthetic cells are all valid signed shares, including zeros.
            for field, actor in (("foreign", FOREIGN), ("prop", TRUST)):
                shares = fields[field]
                key = f"synthetic/{session.day}/{code}/{field}/1"
                rows.append(Observation(
                    session.day, code, actor, shares, "shares", "daily", SOURCE_VARIANT, True,
                    session.release_at, session.release_at, 1, key,
                    sha256(f"{key}/{shares}".encode()).hexdigest(),
                ))
    return rows, calendar, roster


class SelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows, cls.calendar, cls.roster = fixture()
        cls.a1 = next(row for row in cls.rows if (row.day, row.code, row.actor) == (END, "A1", FOREIGN))
        cls.rolling = (
            with_source(cls.a1, "synthetic/rolling/known", cadence="rolling", net_shares=999_999),
            with_source(cls.a1, "synthetic/rolling/later", cadence="rolling", net_shares=-999_999,
                        first_known_at=NOON + timedelta(hours=1)),
        )

    def normalize(self, rows, decision=NOON, roster=None, calendar=None):
        return normalize(rows, calendar or self.calendar, roster or self.roster, decision)

    def select_and_normalize(self, rows, decision=NOON, roster=None, calendar=None):
        return self.normalize(select_daily(rows, decision).daily, decision, roster, calendar)

    def test_mixed_source_matches_daily_baseline_and_persists_audit_in_sqlite(self):
        daily = select_daily(self.rows, NOON)
        mixed = select_daily([*self.rows, *self.rolling], NOON)
        self.assertEqual(daily.daily, mixed.daily)
        self.assertEqual(mixed, select_daily(reversed([*self.rows, *self.rolling]), NOON))
        self.assertEqual((len(mixed.daily), len(mixed.excluded_rolling),
                          len(mixed.excluded_later_known_daily)), (480, 2, 0))
        self.assertEqual(
            {identity.source_key: identity.source_hash for identity in mixed.excluded_rolling},
            {row.source_key: row.source_hash for row in self.rolling},
        )

        baseline = self.normalize(daily.daily)
        observed = self.normalize(mixed.daily)
        self.assertEqual(observed, baseline)
        self.assertEqual(observed.issues, ())
        self.assertEqual(observed.sessions, tuple(session.day for session in SESSIONS))
        self.assertEqual((len(observed.sessions), observed.sessions[-1]), (20, END))
        self.assertEqual((observed.active_count, observed.required_count, observed.eligible), (4, 4, tuple(TOTALS)))
        self.assertEqual(len(observed.evidence), 480)
        self.assertEqual({row.unit for row in observed.evidence}, {"shares"})
        self.assertEqual([(c.valid_pairs, c.expected_pairs) for c in observed.coverage], [(60, 60)] * 4)
        self.assertEqual([ref.mean for ref in observed.references], [100, 0])
        for ref in observed.references:
            self.assertAlmostEqual(ref.sigma, sqrt(50_000), delta=1e-9)

        with tempfile.TemporaryDirectory(prefix="fie-phase1e-") as tmp:
            target = Path(tmp) / "synthetic-selection.sqlite"
            with closing(sqlite3.connect(target)) as db, db:
                db.executescript("""
                    CREATE TABLE flow (
                        run TEXT, industry TEXT, actor TEXT, shares INTEGER, z REAL,
                        PRIMARY KEY (run, industry, actor)
                    );
                    CREATE TABLE excluded_rolling (
                        day TEXT, code TEXT, actor TEXT, revision INTEGER, source_key TEXT,
                        source_hash TEXT, published_at TEXT, first_known_at TEXT
                    );
                """)
                for name, result in (("daily", baseline), ("mixed", observed)):
                    db.executemany("INSERT INTO flow VALUES (?, ?, ?, ?, ?)", [
                        (name, item.industry, *astuple(flow))
                        for item in result.output for flow in item.flows
                    ])
                db.executemany("INSERT INTO excluded_rolling VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
                    (row.day.isoformat(), row.code, row.actor, row.revision, row.source_key,
                     row.source_hash, row.published_at.isoformat(), row.first_known_at.isoformat())
                    for row in mixed.excluded_rolling
                ])

            with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as db:
                self.assertEqual(db.execute("PRAGMA quick_check").fetchall(), [("ok",)])
                sql = "SELECT industry, actor, shares, z, typeof(shares) FROM flow WHERE run=? ORDER BY industry, actor"
                saved = db.execute(sql, ("mixed",)).fetchall()
                self.assertEqual(saved, db.execute(sql, ("daily",)).fetchall())
                self.assertEqual(len(saved), 8)
                for industry, actor, shares, z, storage_type in saved:
                    leg = ACTORS.index(actor)
                    self.assertEqual(shares, TOTALS[industry][leg])
                    self.assertEqual(storage_type, "integer")
                    self.assertAlmostEqual(z, (shares - (100, 0)[leg]) / sqrt(50_000), delta=1e-9)
                self.assertEqual(db.execute("SELECT * FROM excluded_rolling ORDER BY source_key").fetchall(), [
                    (row.day.isoformat(), row.code, row.actor, row.revision, row.source_key,
                     row.source_hash, row.published_at.isoformat(), row.first_known_at.isoformat())
                    for row in sorted(self.rolling, key=lambda row: row.source_key)
                ])

    def test_normalizer_rejects_direct_mixed_input(self):
        result = self.normalize([*self.rows, *self.rolling])
        self.assertEqual(result.issues, ("mixed_or_unverified_source:2026-09-28/A1",))
        self.assertEqual(result.output, ())

    def test_fetcher_mapping_adapter_alias_and_separate_dealer(self):
        fetched = fetch_fixture_day(SESSIONS[-1], self.roster.active_members, TOTALS)["A1"]
        self.assertEqual(fetched, {"foreign": 400, "prop": -100, "total": 300})
        fields = {"code": "A1", "date_bucket": END.isoformat(), "foreign_net": fetched["foreign"],
                  "investment_trust_net": fetched["prop"], "dealer_net": 900_000}
        adapter = T86Adapter(emit_industry_rollup=False)
        self.assertEqual({signal.signal_type: (signal.value, signal.unit) for signal in adapter.adapt(fields)},
                         {"foreign_net": (400, "zhang"), "prop_net": (-100, "zhang"),
                          "dealer_net": (900_000, "zhang")})
        conflicting = {**fields, "prop_net": 7}
        self.assertEqual({signal.signal_type: signal.value for signal in adapter.adapt(conflicting)}["prop_net"], 7)

        trust = next(row for row in self.rows if (row.day, row.code, row.actor) == (END, "A1", TRUST))
        dealer = with_source(trust, "synthetic/domestic-dealer", actor=DEALER, net_shares=900_000)
        baseline = self.select_and_normalize(self.rows)
        self.assertEqual(self.select_and_normalize([*self.rows, dealer]), baseline)
        replaced = [dealer if row == trust else row for row in self.rows]
        self.assertEqual(self.select_and_normalize(replaced).issues, ("insufficient_paired_cohort",))
        with self.assertRaisesRegex(ValueError, "unattested_actor"):
            select_daily([*self.rows, replace(trust, actor="prop_net")], NOON)

    def test_unknown_cadence_and_unverified_variant_fail_before_selection(self):
        for changes, reason in (({"cadence": "snapshot"}, "unknown_cadence"),
                                ({"cadence": ""}, "unknown_cadence"),
                                ({"variant": "unknown"}, "unverified_source_variant")):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, reason):
                select_daily([*self.rows, replace(self.rolling[1], **changes)], NOON)

    def test_missing_or_ambiguous_units_fail_for_daily_and_rolling(self):
        for row in (self.a1, self.rolling[1]):
            for unit in (None, "", "zhang", "lots"):
                with self.subTest(cadence=row.cadence, unit=unit), self.assertRaisesRegex(ValueError, "unverified_share_unit"):
                    select_daily([*self.rows, replace(row, unit=unit)], NOON)

    def test_duplicate_daily_revision_fails_even_if_later_known_or_conflicting(self):
        for duplicate in (self.a1, replace(self.a1, first_known_at=NOON + timedelta(hours=1)),
                          with_source(self.a1, "synthetic/conflict", net_shares=600)):
            with self.subTest(duplicate=duplicate), self.assertRaisesRegex(ValueError, "duplicate_daily_revision"):
                select_daily([*self.rows, duplicate], NOON)

    def test_missing_or_inconsistent_availability_and_lineage_fail(self):
        for changes, reason in (
            ({"first_known_at": None}, "invalid_availability"),
            ({"published_at": self.a1.published_at.replace(tzinfo=None)}, "invalid_availability"),
            ({"published_at": NOON + timedelta(hours=1)}, "invalid_availability"),
            ({"source_hash": ""}, "invalid_identity"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, reason):
                select_daily([replace(self.a1, **changes)], NOON)
        with self.assertRaisesRegex(ValueError, "must include a UTC offset"):
            select_daily(self.rows, NOON.replace(tzinfo=None))

    def test_later_known_daily_is_audited_and_never_fills_earlier_coverage(self):
        late_time = NOON + timedelta(hours=1)
        late = with_source(self.a1, "synthetic/revision-2", revision=2, net_shares=600,
                           published_at=late_time, first_known_at=late_time)
        early = select_daily([*self.rows, late], NOON)
        (identity,) = early.excluded_later_known_daily
        self.assertEqual((identity.source_key, identity.first_known_at), (late.source_key, late_time))
        self.assertEqual(self.normalize(early.daily), self.select_and_normalize(self.rows))
        for decision in (late_time, late_time + timedelta(hours=1)):
            after = select_daily([*self.rows, late], decision)
            self.assertEqual(after.excluded_later_known_daily, ())
            result = self.normalize(after.daily, decision)
            self.assertEqual([item.flows[0].total_shares for item in result.output], [600, 200, 0, -200])
            self.assertIn(late, result.evidence)
        absent = self.select_and_normalize([late if row == self.a1 else row for row in self.rows])
        self.assertEqual(absent.coverage[0].valid_pairs, 59)
        self.assertEqual(absent.issues, ("insufficient_paired_cohort",))
        self.assertFalse(absent.output)

    def test_twenty_completed_sessions_without_fallback(self):
        for sessions in (SESSIONS[:-1], (*SESSIONS[:-1], replace(SESSIONS[-1], completed=False))):
            with self.subTest(sessions=len(sessions)):
                result = self.select_and_normalize(self.rows, calendar=replace(self.calendar, sessions=sessions))
                self.assertEqual(result.issues, ("incomplete_session_window",))
                self.assertFalse(result.output)

    def test_coverage_threshold_counts_active_industries_and_requires_pairs(self):
        gap = [replace(row, validated=False) if row == self.a1 else row for row in self.rows]
        result = self.select_and_normalize(gap)
        self.assertEqual((result.coverage[0].valid_pairs, result.eligible), (59, ("B", "C", "D")))
        self.assertFalse(result.output)
        members = {**self.roster.active_members, "A": ("A1", "A2")}
        too_few = self.select_and_normalize(self.rows, roster=replace(self.roster, active_members=members))
        self.assertEqual((too_few.coverage[0].valid_pairs, too_few.coverage[0].issues),
                         (40, ("insufficient_members",)))
        self.assertFalse(too_few.output)
        for extra, required in (("E", 4), ("EF", 5), ("EFGH", 7)):
            members = {**self.roster.active_members, **{group: (group + "1",) for group in extra}}
            result = self.select_and_normalize(self.rows, roster=replace(self.roster, active_members=members))
            self.assertEqual((result.active_count, result.required_count, result.eligible),
                             (len(members), required, tuple(TOTALS)))
            self.assertEqual(len(result.output), 4 if required == 4 else 0)

    def test_zero_dispersion_in_either_actor_suppresses_both_legs(self):
        for actor in ACTORS:
            with self.subTest(actor=actor):
                rows = [replace(row, net_shares=0) if row.actor == actor else row for row in self.rows]
                result = self.select_and_normalize(rows)
                self.assertEqual(result.eligible, tuple(TOTALS))
                self.assertEqual(result.issues, (f"invalid_dispersion:{actor}",))
                self.assertEqual(result.output, ())

    def test_measured_zero_z_keeps_both_legs(self):
        totals = {industry: (foreign, TOTALS[industry][1])
                  for industry, foreign in zip(TOTALS, (3, 2, 2, 1))}
        rows, calendar, roster = fixture(totals)
        result = self.select_and_normalize(rows, roster=roster, calendar=calendar)
        for item in result.output[1:3]:
            self.assertEqual(tuple(flow.actor for flow in item.flows), ACTORS)
            self.assertEqual(item.flows[0].z, 0)
        self.assertEqual(len(result.output), 4)
