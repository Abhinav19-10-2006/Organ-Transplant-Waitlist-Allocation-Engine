import json
from pathlib import Path
import subprocess
import sys
import unittest

from ps127.commands import _candidate


ROOT = Path(__file__).resolve().parents[1]
COMMAND = [
    sys.executable, "-m", "ps127",
    "--candidates", "examples/candidates.csv",
    "--donors", "examples/donors.csv",
    "--transport", "examples/transport.csv",
    "--events", "examples/events.jsonl",
]


class CommandTests(unittest.TestCase):
    def test_missing_clinical_timestamp_reports_effective_listing_time(self):
        parsed = _candidate({
            "candidate_id": "K1",
            "organ": "KIDNEY",
            "blood": "O",
            "hla_a": "1/2",
            "hla_b": "3/4",
            "hla_dr": "5/6",
            "age": "40",
            "weight_kg": "70",
            "hospital": "H1",
            "city": "C1",
            "zone": "Z1",
            "listed_at": "2026-12-09T10:00:00Z",
        })
        self.assertEqual(parsed.clinical_at, parsed.candidate.listed_at)

    def test_missing_required_candidate_field_has_field_name(self):
        with self.assertRaisesRegex(ValueError, "age is required"):
            _candidate({
                "candidate_id": "K1",
                "organ": "KIDNEY",
                "blood": "O",
                "hla_a": "1/2",
                "hla_b": "3/4",
                "hla_dr": "5/6",
                "weight_kg": "70",
                "hospital": "H1",
                "city": "C1",
                "zone": "Z1",
                "listed_at": "2026-12-09T10:00:00Z",
            })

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
