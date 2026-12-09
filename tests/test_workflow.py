from dataclasses import replace
from datetime import timedelta
import unittest

from ps127.models import Organ, Status
from ps127.offers import OfferEngine, Refusals
from ps127.waitlist import Waitlist
from tests.test_matching import MATRIX, NOW, candidate, donor, rankings


class WaitlistTests(unittest.TestCase):
    def test_inactive_time_is_excluded_and_stale_boundary_is_inclusive(self):
        waitlist = Waitlist()
        listing = candidate("id", listed_at=NOW, eligible_wait=timedelta(0))
        key = listing.candidate_id, listing.organ
        waitlist.register(listing)
        waitlist.set_status(key, Status.INACTIVE, NOW + timedelta(days=10))
        waitlist.set_status(key, Status.ACTIVE, NOW + timedelta(days=40))
        waitlist.update_clinical(key, NOW + timedelta(days=40), dialysis_days=90)
        before = waitlist.get(key, NOW + timedelta(days=129, hours=23))
        self.assertEqual(before.status, Status.ACTIVE)
        exact = waitlist.get(key, NOW + timedelta(days=130))
        self.assertEqual(exact.status, Status.STALE)
        self.assertEqual(exact.eligible_wait, timedelta(days=100))
        waitlist.update_clinical(key, NOW + timedelta(days=131), dialysis_days=180)
        self.assertEqual(waitlist.get(key, NOW + timedelta(days=131)).status, Status.ACTIVE)

    def test_waiting_time_accumulates_across_multiple_active_periods(self):
        waitlist = Waitlist()
        listing = candidate("id", listed_at=NOW, eligible_wait=timedelta(0))
        key = listing.candidate_id, listing.organ
        waitlist.register(listing)

        waitlist.set_status(key, Status.INACTIVE, NOW + timedelta(days=10))
        waitlist.set_status(key, Status.ACTIVE, NOW + timedelta(days=20))
        waitlist.set_status(key, Status.INACTIVE, NOW + timedelta(days=35))
        waitlist.set_status(key, Status.ACTIVE, NOW + timedelta(days=50))

        current = waitlist.get(key, NOW + timedelta(days=60))
        self.assertEqual(current.eligible_wait, timedelta(days=35))
        self.assertEqual(current.status, Status.ACTIVE)

    def test_relist_at_ninety_days_preserves_prior_eligible_wait(self):
        for days, expected in [(90, 61), (91, 1)]:
            with self.subTest(days=days):
                waitlist = Waitlist()
                listing = candidate("id", eligible_wait=timedelta(0))
                key = listing.candidate_id, listing.organ
                waitlist.register(listing)
                waitlist.set_status(key, Status.TRANSPLANTED, NOW)
                relisted_at = NOW + timedelta(days=days)
                waitlist.relist(key, relisted_at, graft_failure=True)
                current = waitlist.get(key, relisted_at + timedelta(days=1))
                self.assertEqual(current.eligible_wait, timedelta(days=expected))
                self.assertEqual(current.listed_at, listing.listed_at if days == 90 else relisted_at)


class OfferTests(unittest.TestCase):
    def make_engine(self, listings, offers=None):
        waitlist = Waitlist()
        for listing in listings:
            waitlist.register(replace(listing, eligible_wait=timedelta(0)))
        return OfferEngine(waitlist, offers or [donor()], MATRIX)

    def test_refusal_inclusive_365_days_and_expiry(self):
        ledger = Refusals()
        for days in (0, 200, 365):
            ledger.record("A", NOW + timedelta(days=days))
        self.assertEqual(ledger.active(NOW + timedelta(days=365)), {"A"})
        self.assertEqual(ledger.active(NOW + timedelta(days=455)), set())
        for days in (0, 200, 366):
            ledger.record("B", NOW + timedelta(days=days))
        self.assertNotIn("B", ledger.active(NOW + timedelta(days=366)))

    def test_exact_deadline_and_backup_at_exact_four_hours(self):
        engine = self.make_engine([candidate("A"), candidate("B"), candidate("C"), candidate("D")])
        key = ("D1", Organ.KIDNEY)
        engine.start("D1", NOW)
        engine.respond(key, "A", "ACCEPT", NOW + timedelta(hours=1))
        exact = NOW + timedelta(hours=4)
        engine.crossmatch(key, "A", False, exact)
        engine.respond(key, "B", "ACCEPT", exact)
        engine.crossmatch(key, "B", True, exact)
        self.assertEqual(len(engine.match_runs), 1)
        self.assertEqual(engine.allocations[0].candidate_id, "B")
        self.assertEqual(engine.allocations[0].at, exact)
        self.assertEqual([entry.candidate_id for entry in engine.audit if entry.event == "BACKUP_CALLED"],
                         ["B", "C"])
        self.assertEqual([entry.deadline for entry in engine.audit if entry.event == "OFFERED"],
                         [NOW + timedelta(hours=1), exact + timedelta(minutes=30)])
        failed = next(entry for entry in engine.audit if entry.event == "CROSSMATCH")
        self.assertEqual((failed.outcome, failed.elapsed), ("FAIL", timedelta(hours=4)))
        self.assertEqual([entry.candidate_id for entry in engine.audit if entry.outcome == "BACKUP_PROMOTED"],
                         ["B"])

    def test_late_response_is_logged_with_reason(self):
        engine = self.make_engine([candidate("A"), candidate("B")])
        engine.start("D1", NOW)
        engine.respond(("D1", Organ.KIDNEY), "A", "ACCEPT", NOW + timedelta(hours=1, seconds=1))
        ignored = engine.audit[-1]
        self.assertEqual((ignored.event, ignored.candidate_id, ignored.outcome),
                         ("RESPONSE_IGNORED", "A", "AFTER_DEADLINE:ACCEPT"))

    def test_after_four_hours_reranks_using_new_status(self):
        engine = self.make_engine([candidate("A"), candidate("B"), candidate("C")])
        key = ("D1", Organ.KIDNEY)
        engine.start("D1", NOW)
        engine.respond(key, "A", "ACCEPT", NOW)
        late = NOW + timedelta(hours=4, microseconds=1)
        engine.waitlist.set_status(("B", Organ.KIDNEY), Status.INACTIVE, late)
        engine.crossmatch(key, "A", False, late)
        engine.respond(key, "C", "ACCEPT", late)
        engine.crossmatch(key, "C", True, late)
        self.assertEqual(len(engine.match_runs), 2)
        self.assertEqual(rankings(engine.match_runs[-1]), ["A", "C"])
        self.assertEqual(engine.allocations[0].candidate_id, "C")
        rerun = next(entry for entry in engine.audit if entry.event == "RERUN")
        self.assertEqual(rerun.elapsed, timedelta(hours=4, microseconds=1))

    def test_medical_refusal_does_not_count_and_timeout_does(self):
        offers = [donor(donor_id=str(i)) for i in range(4)]
        engine = self.make_engine([candidate("A")], offers)
        for i in range(4):
            at = NOW + timedelta(hours=i * 2)
            engine.start(str(i), at)
            if i < 3:
                decision = "REFUSE_MEDICAL" if i == 0 else "REFUSE_NONMEDICAL"
                engine.respond((str(i), Organ.KIDNEY), "A", decision, at)
        self.assertEqual(engine.refusals.active(NOW + timedelta(hours=6)), set())
        engine.finish()
        self.assertEqual(engine.refusals.active(NOW + timedelta(hours=7)), {"A"})
        self.assertEqual(engine.audit[-2].outcome, "TIMEOUT")

    def test_top_liver_receives_kidney_even_when_kidney_rank_is_fifty(self):
        liver = candidate("Z", Organ.LIVER)
        kidney = candidate("Z")
        others = [candidate(f"C{i:02}") for i in range(49)]
        engine = self.make_engine([liver, kidney, *others], [donor(Organ.LIVER), donor()])
        engine.start("D1", NOW)
        self.assertEqual(engine.match_runs[-1].ranked[49].candidate.candidate_id, "Z")
        key = ("D1", Organ.LIVER)
        engine.respond(key, "Z", "ACCEPT", NOW)
        engine.crossmatch(key, "Z", True, NOW)
        self.assertEqual(len(engine.allocations), 1)
        self.assertEqual(engine.allocations[0].organs, (Organ.LIVER, Organ.KIDNEY))
        self.assertEqual(engine.waitlist.get(("Z", Organ.KIDNEY), NOW).status, Status.TRANSPLANTED)
        held = next(entry for entry in engine.audit
                    if entry.event == "COMPANION_HELD" and entry.organ == Organ.KIDNEY)
        self.assertEqual(held.outcome, "HELD_FOR_LIVER_RANK_1; KIDNEY_RANK_50")
        self.assertEqual(
            [(entry.candidate_id, entry.run_number, entry.outcome)
             for entry in engine.audit if entry.event == "ALLOCATED" and entry.organ == Organ.KIDNEY],
            [("Z", held.run_number, "MULTI_ORGAN_OVERRIDE")],
        )

    def test_kidney_hold_released_when_top_liver_candidate_refuses(self):
        engine = self.make_engine(
            [candidate("A", Organ.LIVER, meld=35), candidate("A"),
             candidate("B", Organ.LIVER), candidate("C")],
            [donor(Organ.LIVER), donor()],
        )
        engine.start("D1", NOW)
        self.assertFalse([entry for entry in engine.audit
                          if entry.organ == Organ.KIDNEY and entry.event == "OFFERED"])
        refused_at = NOW + timedelta(minutes=10)
        engine.respond(("D1", Organ.LIVER), "A", "REFUSE_NONMEDICAL", refused_at)
        offers = [(entry.organ, entry.candidate_id, entry.at)
                  for entry in engine.audit if entry.event == "OFFERED"]
        self.assertIn((Organ.LIVER, "B", refused_at), offers)
        # The kidney runs on its own the moment the rank-1 liver candidate is out,
        # not after the remaining liver offers play out.
        self.assertEqual([at for organ, _, at in offers if organ == Organ.KIDNEY], [refused_at])
        self.assertEqual(engine.match_runs[-1].donor.organ, Organ.KIDNEY)
        self.assertEqual(engine.match_runs[-1].run_at, refused_at)

    def test_refused_liver_releases_independent_kidney(self):
        engine = self.make_engine([candidate("A", Organ.LIVER), candidate("A")], [donor(Organ.LIVER), donor()])
        engine.start("D1", NOW)
        self.assertEqual(len(engine.match_runs), 2)
        engine.respond(("D1", Organ.LIVER), "A", "REFUSE_MEDICAL", NOW)
        self.assertEqual(len(engine.match_runs), 3)
        self.assertEqual(engine.match_runs[-1].donor.organ, Organ.KIDNEY)

    def test_top_heart_receives_compatible_lung(self):
        engine = self.make_engine(
            [candidate("A", Organ.HEART), candidate("A", Organ.LUNG)],
            [donor(Organ.HEART), donor(Organ.LUNG)],
        )
        engine.start("D1", NOW)
        key = ("D1", Organ.HEART)
        engine.respond(key, "A", "ACCEPT", NOW)
        engine.crossmatch(key, "A", True, NOW)
        self.assertEqual(engine.allocations[0].organs, (Organ.HEART, Organ.LUNG))
