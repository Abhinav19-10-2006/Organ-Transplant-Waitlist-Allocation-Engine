import json
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
COMMAND = [
    sys.executable, "-m", "ps127",
    "--candidates", "examples/candidates.csv",
    "--donors", "examples/donors.csv",
    "--transport", "examples/transport.csv",
    "--events", "examples/events.jsonl",
]


class CommandTests(unittest.TestCase):
    def test_sample_rankings_allocations_and_replay(self):
        def run():
            return subprocess.run(COMMAND, cwd=ROOT, check=True, capture_output=True, text=True).stdout

        first = run()
        self.assertEqual(first, run())
        report = json.loads(first)
        rankings = [
            [match["candidate"]["candidate_id"] for match in result["ranked"]]
            for result in report["match_runs"]
        ]
        self.assertEqual(rankings, [
            ["L-URG", "L-LOCAL"],
            ["K-PAED", "K-ZERO", "K-O", "K-AB", "L-URG"],
            ["H-URG", "H-LOCAL"],
            ["K-PAED", "K-ZERO", "K-O", "K-AB"],
        ])
        allocations = [(entry["candidate_id"], entry["organs"]) for entry in report["allocations"]]
        self.assertEqual(allocations, [
            ("L-URG", ["LIVER", "KIDNEY"]), ("H-LOCAL", ["HEART"]), ("K-ZERO", ["KIDNEY"]),
        ])
        self.assertEqual(
            [(entry["candidate_id"], entry["at"]) for entry in report["offer_log"] if entry["outcome"] == "TIMEOUT"],
            [("K-PAED", "2026-12-09T11:30:00+00:00")],
        )
        self.assertEqual(
            {entry["reason"] for entry in report["match_runs"][-1]["skipped"]},
            {"INACTIVE", "TRANSPLANTED"},
        )
