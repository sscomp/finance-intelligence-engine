"""Proposed Phase 2B source pins, separate from the existing portfolio guards."""
from __future__ import annotations

import hashlib
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
# Pin the evidence DTO and the adapter including its in-module snapshot store.
# Review and record any intended pin update alongside the source change.
PROPOSED_BASELINE_SHA256 = {
    "phase3/datamodel/evidence.py": "271da2056bfaccd94dc15f576e6fbf54f06f651184cc707700ecf2984a4fc2fb",
    "phase3/passage_locator.py": "70ec2715de6d74ba7ed64f9ceee3305d64316d3d023d5da3b8f0e6a586e69a0a",
}


class TestPassageLocatorIntegrity(unittest.TestCase):
    def test_candidate_locator_source_matches_inventory(self):
        for path, expected in PROPOSED_BASELINE_SHA256.items():
            with self.subTest(path=path):
                actual = hashlib.sha256((REPO_ROOT / path).read_bytes()).hexdigest()
                self.assertEqual(actual, expected, f"Review the proposed Phase 2B source pin for {path}")
