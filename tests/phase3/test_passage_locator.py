"""Offline passage verification against a synthetic local filing and SQLite."""
from __future__ import annotations

import hashlib
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from phase3.datamodel import (
    CompanyScore,
    Evidence,
    ScoreBreakdown,
    SourceLocator,
    make_quote_sha256,
)
from phase3.graph.explain_score import explain_score as explain_graph_score
from phase3.graph.sqlite_store import SqlGraphStore
from phase3.passage_locator import (
    MAX_DOCUMENT_BYTES,
    MAX_PASSAGE_CHARS,
    MAX_PROVENANCE_BYTES,
    DocumentSnapshotStore,
    PlainTextDocument,
    SnapshotIntegrityError,
)
from phase3.persistence.score_repo import ScoreRepository
from phase3.persistence.sqlite import ACCESS_READONLY, SQLiteStore
from phase3.pipeline import InputBundle, InputDimension
from phase3.pipeline.graph_writer import GraphWriter
from phase3.pipeline.scoring_pipeline import PipelineResult
from phase3.pipeline.snapshot_writer import SnapshotWriter, SnapshotWriterConfig
from phase3.scoring.company import CompanyScorer
from phase3.scoring.explain import explain_score


SOURCE_REF = "tests/phase3/fixtures/synthetic_annual_filing.txt"
FIXTURE = Path(__file__).resolve().parents[2] / SOURCE_REF
QUOTE = "股東權益報酬率（ROE）為 18.5%。"
AS_OF = datetime(2026, 12, 9, tzinfo=timezone.utc)


class TestPlainTextDocument(unittest.TestCase):
    def test_original_bytes_define_id_and_code_point_offsets(self) -> None:
        content = "\ufeff📄 表\r\nCafe\u0301\u00a0\t18.5%\r\n".encode("utf-8")
        document = PlainTextDocument(content)
        self.assertEqual(document.text.encode("utf-8"), content)
        self.assertEqual(
            document.document_id, "utf8-text-v1:sha256:" + hashlib.sha256(content).hexdigest(),
        )
        locator = document.locate(6, len(document.text))
        self.assertEqual(document.resolve(locator), "Cafe\u0301\u00a0\t18.5%\r\n")
        self.assertEqual(locator.quote_sha256, make_quote_sha256("Cafe\u0301 18.5%"))
        self.assertNotEqual(locator.quote_sha256, make_quote_sha256("Café 18.5%"))

    def test_rejects_malformed_utf8_and_mutable_input(self) -> None:
        with self.assertRaises(UnicodeDecodeError):
            PlainTextDocument(b"\xff")
        with self.assertRaises(TypeError):
            PlainTextDocument(bytearray(b"text"))

    def test_rewrap_preserves_quote_hash_but_changes_document_id(self) -> None:
        original = PlainTextDocument(b"18.5%\r\n ROE")
        rewrapped = PlainTextDocument("18.5%\u00a0ROE".encode("utf-8"))
        locator = original.locate(0, len(original.text))
        self.assertEqual(locator.quote_sha256, rewrapped.locate(0, len(rewrapped.text)).quote_sha256)
        with self.assertRaisesRegex(ValueError, "document ID"):
            rewrapped.resolve(locator)

    def test_changed_number_fails_document_and_quote_verification(self) -> None:
        original = PlainTextDocument(b"ROE 18.5%")
        changed = PlainTextDocument(b"ROE 19.5%")
        locator = original.locate(0, len(original.text))
        with self.assertRaisesRegex(ValueError, "document ID"):
            changed.resolve(locator)
        stale_quote = replace(locator, document_id=changed.document_id)
        with self.assertRaisesRegex(ValueError, "quote hash"):
            changed.resolve(stale_quote)

    def test_rejects_malformed_ranges(self) -> None:
        document = PlainTextDocument(b"18.5%  ")
        invalid_ranges = [(-1, 5), (4, 3), (1, 1), (0, 8), (0, None), (False, 4), (0, 4.5), ("0", 4)]
        for start, end in invalid_ranges:
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                document.locate(start, end)
        with self.assertRaisesRegex(ValueError, "non-whitespace"):
            document.locate(5, 7)
        locator = document.locate(0, 5)
        with self.assertRaisesRegex(ValueError, "document length"):
            document.resolve(replace(locator, char_end=8))
        with self.assertRaisesRegex(ValueError, "quote hash"):
            document.resolve(replace(locator, char_start=1))

    def test_rejects_incomplete_and_paginated_locators(self) -> None:
        document = PlainTextDocument(b"18.5%")
        locator = document.locate(0, 5)
        self.assertEqual(locator.section, "")
        self.assertIsNone(locator.page)
        self.assertEqual(document.resolve(locator), "18.5%")
        incomplete_locators = [
            None, SourceLocator(), replace(locator, quote_sha256=""), replace(locator, char_start=None),
        ]
        for incomplete in incomplete_locators:
            with self.subTest(locator=incomplete), self.assertRaises(ValueError):
                document.resolve(incomplete)
        with self.assertRaisesRegex(ValueError, "page numbers"):
            document.resolve(replace(locator, page=1))
        with self.assertRaisesRegex(ValueError, "source URLs"):
            document.resolve(replace(locator, source_url="https://example.org/filing#page=1"))
        with self.assertRaisesRegex(ValueError, "section"):
            document.locate(0, 5, section=5)

    def test_rejects_missing_source_reference_for_evidence(self) -> None:
        with self.assertRaisesRegex(ValueError, "source reference"):
            PlainTextDocument(b"18.5%").make_evidence(
                0, 5, source_ref=" ", raw_value="18.5%", description="ROE", timestamp=AS_OF,
            )

    def test_locator_payload_never_rounds_numbers_or_accepts_booleans(self) -> None:
        for field, value in [("char_start", False), ("char_end", 5.5), ("page", True)]:
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                SourceLocator.from_dict({field: value})
        locator = SourceLocator.from_dict({"char_start": "0", "char_end": "5", "quote_sha256": None})
        self.assertEqual(locator, SourceLocator(char_start=0, char_end=5))

    def test_old_evidence_without_locator_or_metadata_still_loads(self) -> None:
        payload = {
            "evidence_id": "legacy-id", "source_type": "config", "source_ref": "legacy-ref",
            "raw_value": "18.5%", "description": "ROE", "timestamp": AS_OF.isoformat(),
        }
        for legacy in [payload, {**payload, "locator": None, "metadata": None}]:
            with self.subTest(payload=legacy):
                evidence = Evidence.from_dict(legacy)
                self.assertIsNone(evidence.locator)
                self.assertEqual(evidence.metadata, {})


class TestDocumentSnapshotStore(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "archive"
        self.root.mkdir(mode=0o700)
        self.archive = DocumentSnapshotStore(self.root)
        self.content = b"ROE 18.5%\nROE 18.5%"
        self.provenance = {"source_ref": "https://example.org/filing", "encoding": "utf-8"}
        self.document = self.archive.retain(self.content, provenance=self.provenance)
        self.entry = next(self.root.iterdir())

    def evidence(self, start=0, end=9, **overrides) -> Evidence:
        values = {"raw_value": "18.5%", "description": "ROE", "timestamp": AS_OF, **overrides}
        return self.archive.make_evidence(self.document.document_id, start, end, **values)

    def test_idempotent_range_and_retention_with_concurrent_publish(self) -> None:
        # Start concurrent writers on a fresh key so they can race to publish.
        content = self.content + b"\n"
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(self.archive.retain, content, provenance=self.provenance) for _ in range(8)]
            documents = [future.result() for future in futures]
        self.assertTrue(all(document == documents[0] for document in documents))
        before = self.entry.stat()
        self.assertEqual(self.archive.retain(self.content, provenance=self.provenance), self.document)
        after = self.entry.stat()
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))
        self.assertEqual(after.st_mode & 0o777, 0o400)
        self.assertEqual(len(list(self.root.iterdir())), 2)

        original = self.evidence()
        same = self.evidence(section="Other label", description="Same range")
        duplicate = self.evidence(10, 19)
        self.assertEqual(original.evidence_id, same.evidence_id)
        self.assertNotEqual(original.evidence_id, self.evidence(raw_value="0.185").evidence_id)
        self.assertNotEqual(original.evidence_id, duplicate.evidence_id)
        self.assertEqual(original.locator.quote_sha256, duplicate.locator.quote_sha256)
        self.assertEqual(self.archive.resolve_evidence(same).text, "ROE 18.5%")
        with self.assertRaisesRegex(SnapshotIntegrityError, "Evidence ID"):
            self.archive.resolve_evidence(replace(original, locator=duplicate.locator))

    def test_missing_wrong_version_and_corrupt_archive_fail_closed(self) -> None:
        evidence = self.evidence()
        locator = evidence.locator
        assert locator is not None
        with self.assertRaisesRegex(ValueError, "document ID"):
            self.archive.resolve(replace(locator, document_id=locator.document_id.replace("v1", "v2")))
        with self.assertRaisesRegex(ValueError, "document ID"):
            self.archive.resolve(replace(locator, document_id=str(self.entry)))
        with self.assertRaisesRegex(ValueError, "quote hash"):
            self.archive.resolve(replace(locator, char_start=1))
        saved = self.entry.read_bytes()
        self.entry.chmod(0o600)
        self.entry.write_bytes(saved[:-1] + b"!")
        self.entry.chmod(0o400)
        with self.assertRaisesRegex(SnapshotIntegrityError, "content does not match"):
            self.archive.resolve_evidence(evidence)
        self.entry.chmod(0o600)
        self.entry.write_bytes(b"invalid envelope")
        self.entry.chmod(0o400)
        with self.assertRaisesRegex(SnapshotIntegrityError, "provenance header"):
            self.archive.resolve_evidence(evidence)
        self.entry.unlink()
        with self.assertRaisesRegex(FileNotFoundError, "Snapshot is missing"):
            self.archive.resolve_evidence(evidence)

    def test_provenance_conflicts_and_substitution_fail(self) -> None:
        evidence = self.evidence()
        altered = {**self.provenance, "encoding": "unverified"}
        with self.assertRaisesRegex(SnapshotIntegrityError, "different retained provenance"):
            self.archive.retain(self.content, provenance=altered)
        self.assertEqual(self.archive.resolve_evidence(evidence).provenance, self.provenance)
        for item in [replace(evidence, source_ref="fake"), replace(evidence, metadata={})]:
            with self.assertRaisesRegex(SnapshotIntegrityError, "retained snapshot provenance"):
                self.archive.resolve_evidence(item)
        # A valid archive of the same bytes from another intake still has a different pin.
        self.entry.unlink()
        self.archive.retain(self.content, provenance=altered)
        self.assertEqual(self.archive.resolve(evidence.locator), "ROE 18.5%")
        with self.assertRaisesRegex(SnapshotIntegrityError, "retained snapshot provenance"):
            self.archive.resolve_evidence(evidence)

    def test_rejects_unsafe_paths_and_entry_types(self) -> None:
        evidence = self.evidence()
        alias = self.root.parent / "alias"
        alias.symlink_to(self.root.parent, target_is_directory=True)
        with self.assertRaisesRegex(SnapshotIntegrityError, "unsafe"):
            DocumentSnapshotStore(alias / self.root.name).resolve_evidence(evidence)
        with self.assertRaisesRegex(ValueError, "traversal"):
            DocumentSnapshotStore(self.root / ".." / "archive")
        self.root.chmod(0o755)
        with self.assertRaisesRegex(SnapshotIntegrityError, "0700"):
            self.archive.resolve_evidence(evidence)
        self.root.chmod(0o700)
        other = self.entry.rename(self.root.parent / "outside")
        self.entry.symlink_to(other)
        with self.assertRaisesRegex(SnapshotIntegrityError, "safely opened"):
            self.archive.resolve_evidence(evidence)
        with self.assertRaisesRegex(SnapshotIntegrityError, "safely opened"):
            self.archive.retain(self.content, provenance=self.provenance)
        self.assertTrue(self.entry.is_symlink())
        self.entry.unlink()
        os.mkfifo(self.entry, mode=0o400)
        with self.assertRaisesRegex(SnapshotIntegrityError, "regular file"):
            self.archive.resolve_evidence(evidence)

    def test_write_failure_leaves_no_partial_entry(self) -> None:
        content = b"other version"
        with patch("phase3.passage_locator.os.link", side_effect=OSError("publish failed")):
            with self.assertRaisesRegex(OSError, "publish failed"):
                self.archive.retain(content, provenance=self.provenance)
        self.assertEqual(list(self.root.iterdir()), [self.entry])
        document = self.archive.retain(content, provenance=self.provenance)
        self.assertEqual(self.archive.resolve(document.locate(0, len(content))), "other version")

    def test_document_passage_and_provenance_bounds(self) -> None:
        with self.assertRaisesRegex(ValueError, "snapshot byte limit"):
            self.archive.retain(b"x" * (MAX_DOCUMENT_BYTES + 1), provenance=self.provenance)
        content = b"x" * (MAX_PASSAGE_CHARS + 1)
        document = self.archive.retain(content, provenance=self.provenance)
        self.assertEqual(len(document.resolve(document.locate(0, MAX_PASSAGE_CHARS))), MAX_PASSAGE_CHARS)
        with self.assertRaisesRegex(ValueError, "code point limit"):
            document.locate(0, len(content))
        with self.assertRaisesRegex(ValueError, "provenance exceeds"):
            self.archive.retain(b"new", provenance={"source_ref": "x" * MAX_PROVENANCE_BYTES})
        with self.assertRaisesRegex(ValueError, "source reference"):
            self.archive.retain(b"new", provenance={})

    def test_oversized_provenance_is_rejected_before_json_serialization(self) -> None:
        provenance = {"source_ref": "x" * (MAX_PROVENANCE_BYTES + 1)}
        with patch("phase3.passage_locator.json.dumps") as serialize:
            with self.assertRaisesRegex(ValueError, "provenance exceeds"):
                self.archive.retain(b"new", provenance=provenance)
            serialize.assert_not_called()


class TestPassageSnapshot(unittest.TestCase):
    def test_duplicate_citations_survive_snapshot_and_both_explainers(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name) / "archive"
        root.mkdir(mode=0o700)
        archive = DocumentSnapshotStore(root)
        provenance = {"source_ref": SOURCE_REF, "encoding": "utf-8"}
        document = archive.retain(FIXTURE.read_bytes(), provenance=provenance)
        ranges = [(127, 147, "Item 7"), (252, 272, "Item 8")]
        citations = [
            archive.make_evidence(
                document.document_id, start, end, raw_value="18.5%", description="Synthetic filing ROE",
                timestamp=AS_OF, section=section,
            )
            for start, end, section in ranges
        ]
        self.assertNotEqual(citations[0].evidence_id, citations[1].evidence_id)
        self.assertEqual(citations[0].locator.quote_sha256, citations[1].locator.quote_sha256)
        for citation in citations:
            self.assertEqual(document.resolve(citation.locator), QUOTE)

        scorer = CompanyScorer(as_of=AS_OF, config_hash="synthetic-filing")
        inputs = {dimension: {} for dimension in scorer.default_dimensions}
        inputs["financial_quality"]["roe"] = float(citations[0].raw_value.rstrip("%")) / 100
        breakdown = scorer.score("synthetic-issuer", inputs, extra_evidence=citations)
        self.assertEqual(breakdown.dimensions[0].factors[0].sub_score, 20.0)
        score = CompanyScore(breakdown, code=breakdown.entity_id, raw_score=breakdown.score)
        self.assertNotIn("evidence_locators", explain_score(scorer.score(score.code, inputs)))

        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "passages.sqlite"
            with SQLiteStore(path) as store:
                graph = SqlGraphStore(store)
                writer = SnapshotWriter(
                    ScoreRepository(store), SnapshotWriterConfig(run_mode="fixture"),
                )
                snapshot_id = writer.write(score, (), config_hash=breakdown.config_hash)
                bundle = InputBundle(
                    "company", "company", score.code, AS_OF.date().isoformat(),
                    dimensions={name: InputDimension(values) for name, values in inputs.items()},
                    generated_at=AS_OF,
                )
                graph_result = GraphWriter(graph).write(PipelineResult(score, bundle, (), snapshot_id))

            with SQLiteStore(path, access_mode=ACCESS_READONLY) as store:
                record = ScoreRepository(store).latest("company", "company", score.code)
                self.assertIsNotNone(record)
                assert record is not None
                self.assertEqual(record.snapshot_id, snapshot_id)
                self.assertEqual(record.breakdown["overall_evidence"][:2], [ev.to_dict() for ev in citations])
                reloaded = ScoreBreakdown.from_dict(record.breakdown)
                self.assertEqual(reloaded, breakdown)
                explained = explain_score(reloaded)["evidence_locators"]
                graph = SqlGraphStore(store, auto_migrate=False)
                graph_explained = explain_graph_score(graph, graph_result.score_node_id).to_dict()
                graph_metadata = graph_explained["score_metadata"]["metadata"]
                self.assertEqual(graph_metadata["snapshot_id"], snapshot_id)
                self.assertEqual(graph_metadata["evidence_locators"], explained)

        self.assertEqual(len(explained), 2)
        resolver = DocumentSnapshotStore(root)
        for (start, end, section), citation, projection in zip(
            ranges, reloaded.overall_evidence[:2], explained, strict=True,
        ):
            with self.subTest(section=section):
                self.assertEqual(projection["evidence_id"], citation.evidence_id)
                self.assertEqual(projection["source_ref"], SOURCE_REF)
                self.assertEqual(projection["verification_status"], "unverified")
                self.assertIn("locator.section", projection["advisory_fields"])
                locator = SourceLocator.from_dict(json.loads(json.dumps(projection["locator"])))
                self.assertEqual((locator.char_start, locator.char_end, locator.section), (start, end, section))
                self.assertEqual(resolver.resolve(locator), QUOTE)
                resolved = resolver.resolve_evidence(citation)
                self.assertEqual(resolved.text, QUOTE)
                self.assertEqual(resolved.provenance, provenance)
