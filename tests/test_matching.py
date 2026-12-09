from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from ps127.matching import Reason, rank_candidates
from ps127.models import Blood, Candidate, Centre, Donor, Organ, Status


NOW = datetime(2026, 12, 9, 10, tzinfo=timezone.utc)
LOCAL = Centre("H1", "C1", "Z1")
CITY = Centre("H2", "C1", "Z1")
ZONE = Centre("H3", "C2", "Z1")
REGION = Centre("H4", "C3", "Z2")
HLA = (("1", "2"), ("3", "4"), ("5", "6"))
OTHER_HLA = (("1", "7"), ("3", "8"), ("5", "9"))
MATRIX = {("H1", "H2"): timedelta(minutes=30),
          ("H1", "H3"): timedelta(hours=1),
          ("H1", "H4"): timedelta(hours=2)}


def donor(organ=Organ.KIDNEY, **updates):
    return replace(Donor("D1", organ, Blood.O, HLA, 35, Decimal("70"), LOCAL, NOW), **updates)


def candidate(candidate_id="C1", organ=Organ.KIDNEY, **updates):
    return replace(Candidate(
        candidate_id, organ, Blood.O, HLA, 40, Decimal("70"), LOCAL,
        NOW - timedelta(days=60), Status.ACTIVE, timedelta(days=60),
        meld=30 if organ == Organ.LIVER else None,
        heart_status=2 if organ == Organ.HEART else None,
    ), **updates)


def rankings(result):
    return [match.candidate.candidate_id for match in result.ranked]


class MatchingTests(unittest.TestCase):
    def test_meld_exactly_35_and_tier_three_override(self):
        recipients = [
            candidate("local", Organ.LIVER, meld=34),
            candidate("far-urgent", Organ.LIVER, centre=ZONE, meld=35),
            candidate("too-far", Organ.LIVER, centre=REGION, meld=40),
            candidate("city-urgent", Organ.LIVER, centre=CITY, meld=35),
        ]
        result = rank_candidates(donor(Organ.LIVER), recipients, MATRIX, NOW)
        self.assertEqual(rankings(result), ["city-urgent", "far-urgent", "local", "too-far"])
        self.assertEqual(result.ranked[1].score.meld, 35)
        self.assertTrue(result.ranked[1].urgency_override)
        self.assertFalse(result.ranked[-1].urgency_override)

    def test_heart_status_one_farther_tier_and_tier_four(self):
        recipients = [candidate("near", Organ.HEART, heart_status=3),
                      candidate("urgent", Organ.HEART, heart_status=1, centre=ZONE),
                      candidate("regional", Organ.HEART, heart_status=1, centre=REGION)]
        result = rank_candidates(donor(Organ.HEART), recipients, MATRIX, NOW)
        self.assertEqual(rankings(result), ["urgent", "near", "regional"])
        self.assertEqual(result.ranked[0].score.heart_status, 1)

    def test_arrival_exact_ischemia_limit(self):
        cases = [(Organ.KIDNEY, 24), (Organ.LIVER, 12), (Organ.HEART, 4)]
        for organ, hours in cases:
            with self.subTest(organ=organ):
                run_at = NOW + timedelta(hours=1)
                routes = {("H1", "H2"): timedelta(hours=hours - 1),
                          ("H1", "H3"): timedelta(hours=hours - 1, microseconds=1)}
                edge = candidate("edge", organ, centre=CITY)
                late = candidate("late", organ, centre=ZONE)
                result = rank_candidates(donor(organ), [edge, late], routes, run_at)
                self.assertEqual(rankings(result), ["edge"])
                self.assertEqual(result.ranked[0].compatibility.projected_arrival, NOW + timedelta(hours=hours))
                self.assertEqual(result.excluded[0].reason, Reason.COLD_ISCHEMIA_LIMIT)

    def test_heart_exactly_seventy_percent(self):
        result = rank_candidates(donor(Organ.HEART), [
            candidate("edge", Organ.HEART, weight_kg=Decimal("100")),
            candidate("just-over", Organ.HEART, weight_kg=Decimal("100.001")),
        ], MATRIX, NOW)
        self.assertEqual(rankings(result), ["edge"])
        self.assertEqual(result.excluded[0].reason, Reason.SIZE_OUT_OF_RANGE)

    def test_listing_timestamp_precedes_candidate_id(self):
        later = candidate("A", listed_at=NOW - timedelta(days=60))
        earlier = replace(later, candidate_id="Z", listed_at=later.listed_at - timedelta(minutes=1))
        other_tz = replace(earlier, candidate_id="Y", listed_at=earlier.listed_at.astimezone(timezone(timedelta(hours=5, minutes=30))))
        result = rank_candidates(donor(), [later, earlier, other_tz], MATRIX, NOW)
        self.assertEqual(rankings(result), ["Y", "Z", "A"])
        self.assertEqual(result, rank_candidates(donor(), [other_tz, earlier, later], MATRIX, NOW))

    def test_o_kidney_exceptions_and_tier_order(self):
        recipients = [
            candidate("o", hla=OTHER_HLA),
            candidate("standard-ab", blood=Blood.AB, hla=OTHER_HLA, eligible_wait=timedelta(days=600)),
            candidate("child-b", blood=Blood.B, hla=OTHER_HLA, age=17, eligible_wait=timedelta(days=300)),
            candidate("zero-a", blood=Blood.A),
            candidate("far-o", centre=CITY, eligible_wait=timedelta(days=600)),
        ]
        result = rank_candidates(donor(), recipients, MATRIX, NOW)
        self.assertEqual(rankings(result), ["child-b", "zero-a", "o", "standard-ab", "far-o"])

    def test_points_status_and_penalty_precedence(self):
        kidney = donor()
        recipients = [
            candidate("penalized", eligible_wait=timedelta(days=300)),
            candidate("active", hla=OTHER_HLA, centre=CITY, dialysis_days=179),
            candidate("inactive", status=Status.INACTIVE, dialysis_days=180),
            candidate("delisted", status=Status.DELISTED),
            candidate("no-route", centre=REGION, status=Status.INACTIVE),
        ]
        result = rank_candidates(kidney, recipients, {("H1", "H2"): timedelta(0)}, NOW,
                                 penalized_candidate_ids={"penalized"})
        self.assertEqual(rankings(result), ["active", "penalized"])
        score = result.ranked[0].score
        self.assertEqual((score.total, score.wait_points, score.dialysis_points, score.hla_points, score.hla_mismatches),
                         (6, 2, 1, 3, 3))
        self.assertEqual({entry.reason for entry in result.skipped}, {Reason.DELISTED, Reason.INACTIVE})
        self.assertEqual(result.excluded[0].reason, Reason.MISSING_TRANSPORT_TIME)
        inactive = next(entry for entry in result.skipped if entry.reason == Reason.INACTIVE)
        self.assertEqual(inactive.waitlist_position, 1)

    def test_abo_age_consent_and_paediatric_priority(self):
        recipients = [
            candidate("adult", eligible_wait=timedelta(days=600), blood=Blood.A),
            candidate("paediatric", blood=Blood.AB, age=17),
            candidate("incompatible", blood=Blood.O),
        ]
        result = rank_candidates(donor(age=17, blood=Blood.A), recipients, MATRIX, NOW)
        self.assertEqual(rankings(result), ["paediatric", "adult"])
        self.assertEqual(result.excluded[0].reason, Reason.ABO_INCOMPATIBLE)
        kidney = donor(age=61)
        consent = replace(recipients[1], candidate_id="consent", consents_to_older_donor=True)
        result = rank_candidates(kidney, [*recipients, consent], MATRIX, NOW)
        self.assertEqual(set(rankings(result)), {"adult", "incompatible", "consent"})
        self.assertEqual(result.excluded[0].reason, Reason.OLDER_DONOR_CONSENT_REQUIRED)

    def test_equal_score_breaks_by_wait_then_hla_then_age(self):
        recipients = [
            candidate("young", age=30, hla=OTHER_HLA, dialysis_days=270),
            candidate("old", age=55, hla=OTHER_HLA, dialysis_days=270),
            candidate("hla"),
            candidate("more-wait", age=60, hla=OTHER_HLA, dialysis_days=270,
                      eligible_wait=timedelta(days=61)),
        ]
        result = rank_candidates(donor(), recipients, MATRIX, NOW)
        self.assertEqual({match.score.total for match in result.ranked}, {8})
        self.assertEqual(rankings(result), ["more-wait", "hla", "young", "old"])
