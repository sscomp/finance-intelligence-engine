"""Exercise the T2 worker's direct and standard input entry points."""
import json
from pathlib import Path
import runpy
import subprocess
import sys
import unittest
from unittest.mock import patch


WORKER = Path(__file__).resolve().parents[1] / "src" / "score_worker.py"


class ScoreWorkerTests(unittest.TestCase):
    def test_freshness_tag_refused_before_scoring(self):
        score = runpy.run_path(str(WORKER))["score"]
        for status in ("FRESH", "STALE", "EXPIRED", "UNAVAILABLE", None):
            with self.subTest(status=status):
                payload = {"signals": [{"metadata": {"freshness_status": status}}]}
                with patch.dict(score.__globals__, {"ScoringPipeline": self.fail}):
                    with self.assertRaisesRegex(ValueError, "^T2_GRAPH_FRESHNESS_NOT_VERIFIED$"):
                        score(payload)

    def test_standard_input_refuses_tagged_rows_without_projection(self):
        payload = {"signals": [{"metadata": {"freshness_status": "FRESH"}}]}
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "instances.t2.src.score_worker"],
            cwd=WORKER.parents[3], input=json.dumps(payload),
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(json.loads(proc.stdout), {"error": "PINNED_SCORING_FAILED"})
