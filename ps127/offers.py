"""Run time-ordered offers, backups, refusal penalties and allocations."""

from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .matching import Match, MatchResult, Transport, compatibility, rank_candidates
from .models import Donor, Organ, Status, utc
from .waitlist import ListingKey, Waitlist


FIRST_RESPONSE = timedelta(minutes=60)
NEXT_RESPONSE = timedelta(minutes=30)
BACKUP_WINDOW = timedelta(hours=4)
REFUSAL_WINDOW = timedelta(days=365)
PENALTY_DURATION = timedelta(days=90)
OfferKey = tuple[str, Organ]


@dataclass(frozen=True)
class AuditEntry:
    at: datetime
    event: str
    donor_id: str
    organ: Organ
    candidate_id: str | None = None
    run_number: int | None = None
    deadline: datetime | None = None
    outcome: str | None = None
    related_organs: tuple[Organ, ...] = ()
    elapsed: timedelta | None = None


@dataclass(frozen=True)
class Allocation:
    at: datetime
    donor_id: str
    candidate_id: str
    organs: tuple[Organ, ...]


@dataclass
class _Sequence:
    donor: Donor
    result: MatchResult
    run_number: int
    queue: deque[Match]
    tried: set[str] = field(default_factory=set)
    current: Match | None = None
    deadline: datetime | None = None
    offered_in_run: int = 0
    timed_out: set[str] = field(default_factory=set)

    @property
    def key(self) -> OfferKey:
        return self.donor.donor_id, self.donor.organ


class Refusals:
    def __init__(self) -> None:
        self._dates: dict[str, deque[datetime]] = defaultdict(deque)
        self._penalty_until: dict[str, datetime] = {}

    def record(self, candidate_id: str, at: datetime) -> None:
        dates = self._dates[candidate_id]
        while dates and at - dates[0] > REFUSAL_WINDOW:
            dates.popleft()
        dates.append(at)
        if len(dates) >= 3:
            self._penalty_until[candidate_id] = at + PENALTY_DURATION

    def active(self, at: datetime) -> frozenset[str]:
        return frozenset(candidate_id for candidate_id, end in self._penalty_until.items() if at < end)


class OfferEngine:
    def __init__(self, waitlist: Waitlist, donors: Iterable[Donor], transport: Transport) -> None:
        self.waitlist = waitlist
        self.transport = dict(transport)
        self.donors: dict[OfferKey, Donor] = {}
        for donor in donors:
            key = donor.donor_id, donor.organ
            if key in self.donors:
                raise ValueError(f"duplicate donor organ {key}")
            self.donors[key] = donor
        self.refusals = Refusals()
        self.match_runs: list[MatchResult] = []
        self.audit: list[AuditEntry] = []
        self.allocations: list[Allocation] = []
        self._sequences: dict[OfferKey, _Sequence] = {}
        self._started_donors: set[str] = set()
        # donor_id -> (liver candidate the kidney is held for, kidney match run number)
        self._held_kidneys: dict[str, tuple[str, int]] = {}
        self._used_organs: set[OfferKey] = set()
        self._time: datetime | None = None

    def _next_deadline(self) -> tuple[datetime, OfferKey] | None:
        return min(
            ((seq.deadline, key) for key, seq in self._sequences.items() if seq.deadline is not None),
            default=None,
        )

    def advance(self, at: datetime) -> None:
        """Expire offers strictly before at, leaving exact-deadline responses eligible."""
        at = utc(at)
        if self._time is not None and at < self._time:
            raise ValueError("commands must be in chronological order")
        next_deadline = self._next_deadline()
        while next_deadline is not None and next_deadline[0] < at:
            self._timeout(*next_deadline)
            next_deadline = self._next_deadline()
        self._time = at

    def finish(self) -> None:
        """Drain unresponded offers. An accepted offer can still await its cross-match."""
        next_deadline = self._next_deadline()
        while next_deadline is not None:
            self._time = next_deadline[0]
            self._timeout(*next_deadline)
            next_deadline = self._next_deadline()

    def start(self, donor_id: str, at: datetime) -> None:
        at = utc(at)
        self.advance(at)
        if donor_id in self._started_donors:
            raise ValueError(f"donor {donor_id} has already been run")
        organs = {organ for key_id, organ in self.donors if key_id == donor_id}
        if not organs.intersection({Organ.HEART, Organ.LIVER, Organ.KIDNEY}):
            raise ValueError(f"no independently matchable organs for donor {donor_id}")
        self._started_donors.add(donor_id)

        if Organ.HEART in organs:
            self._begin(self.donors[donor_id, Organ.HEART], at)
        if Organ.LIVER in organs:
            self._begin(self.donors[donor_id, Organ.LIVER], at)
        kidney = donor_id, Organ.KIDNEY
        # The liver sequence may already have held and released (and so started) the kidney.
        if (
            Organ.KIDNEY in organs
            and donor_id not in self._held_kidneys
            and kidney not in self._sequences
            and kidney not in self._used_organs
        ):
            self._begin(self.donors[kidney], at)

    def _record_match(self, donor: Donor, at: datetime) -> MatchResult:
        result = rank_candidates(
            donor,
            self.waitlist.snapshot(at, donor.organ),
            self.transport,
            at,
            penalized_candidate_ids=self.refusals.active(at),
        )
        self.match_runs.append(result)
        return result

    def _begin(self, donor: Donor, at: datetime, *, previous: _Sequence | None = None) -> None:
        result = self._record_match(donor, at)
        tried = previous.tried if previous is not None else set()
        queue = deque(match for match in result.ranked if match.candidate.candidate_id not in tried)
        seq = _Sequence(donor, result, len(self.match_runs), queue, tried)
        self._sequences[seq.key] = seq
        if previous is None and donor.organ == Organ.LIVER and queue:
            top_id = queue[0].candidate.candidate_id
            if self._eligible_companion(seq, Organ.KIDNEY, top_id, at):
                kidney_result = self._record_match(self.donors[donor.donor_id, Organ.KIDNEY], at)
                kidney_run = len(self.match_runs)
                self._held_kidneys[donor.donor_id] = (top_id, kidney_run)
                kidney_rank = next(
                    (m.rank for m in kidney_result.ranked if m.candidate.candidate_id == top_id), None
                )
                self._log(seq, at, "COMPANION_HELD", top_id, related_organs=(Organ.KIDNEY,))
                self._log_key(
                    (donor.donor_id, Organ.KIDNEY),
                    kidney_run,
                    at,
                    "COMPANION_HELD",
                    top_id,
                    outcome=f"HELD_FOR_LIVER_RANK_1; KIDNEY_RANK_{kidney_rank or 'UNRANKED'}",
                    related_organs=(Organ.LIVER,),
                )

        if queue:
            self._log(seq, at, "PRIMARY_CALLED", queue[0].candidate.candidate_id)
            for backup in list(queue)[1:3]:
                self._log(seq, at, "BACKUP_CALLED", backup.candidate.candidate_id)
        self._offer_next(seq, at)

    def _log(self, seq: _Sequence, at: datetime, event: str, candidate_id: str | None = None, **values) -> None:
        self._log_key(seq.key, seq.run_number, at, event, candidate_id, **values)

    def _log_key(
        self,
        key: OfferKey,
        run_number: int | None,
        at: datetime,
        event: str,
        candidate_id: str | None = None,
        **values,
    ) -> None:
        self.audit.append(AuditEntry(at, event, *key, candidate_id, run_number, **values))

    def _live_reason(self, donor: Donor, key: ListingKey, at: datetime, *, heart_lung: bool = False) -> str | None:
        candidate = self.waitlist.get(key, at)
        check = compatibility(donor, candidate, self.transport, at, heart_lung=heart_lung)
        if check.reason is not None:
            return check.reason.value
        return None if candidate.status == Status.ACTIVE else candidate.status.value

    def _offer_next(self, seq: _Sequence, at: datetime, *, offer_outcome: str | None = None) -> None:
        seq.current = None
        seq.deadline = None
        while seq.queue:
            match = seq.queue.popleft()
            candidate_id = match.candidate.candidate_id
            seq.tried.add(candidate_id)
            reason = self._live_reason(seq.donor, (candidate_id, seq.donor.organ), at)
            if reason is not None:
                self._log(seq, at, "OFFER_SKIPPED", candidate_id, outcome=reason)
                continue
            # Only the rank-1 liver recipient can take the companion kidney, so the hold
            # ends as soon as the liver offer moves to anyone else.
            self._release_kidney(seq, at, keep_for=candidate_id)
            seq.current = match
            limit = FIRST_RESPONSE if seq.offered_in_run == 0 else NEXT_RESPONSE
            seq.deadline = at + limit
            seq.offered_in_run += 1
            self._log(seq, at, "OFFERED", candidate_id, deadline=seq.deadline, outcome=offer_outcome)
            return
        self._log(seq, at, "EXHAUSTED")
        self._release_kidney(seq, at)

    def _release_kidney(self, seq: _Sequence, at: datetime, *, keep_for: str | None = None) -> None:
        donor_id, organ = seq.key
        held = self._held_kidneys.get(donor_id)
        if organ != Organ.LIVER or held is None or held[0] == keep_for:
            return
        del self._held_kidneys[donor_id]
        key = donor_id, Organ.KIDNEY
        if key not in self._used_organs:
            self._log(seq, at, "COMPANION_RELEASED", held[0], related_organs=(Organ.KIDNEY,))
            self._begin(self.donors[key], at)

    def _eligible_companion(self, seq: _Sequence, organ: Organ, candidate_id: str, at: datetime) -> bool:
        key = seq.donor.donor_id, organ
        if key not in self.donors or key in self._used_organs or key in self._sequences:
            return False
        for candidate in self.waitlist.snapshot(at, organ):
            if candidate.candidate_id == candidate_id and candidate.status == Status.ACTIVE:
                check = compatibility(
                    self.donors[key], candidate, self.transport, at, heart_lung=organ == Organ.LUNG
                )
                return check.reason is None
        return False

    def _timeout(self, at: datetime, key: OfferKey) -> None:
        seq = self._sequences[key]
        assert seq.current is not None
        candidate_id = seq.current.candidate.candidate_id
        candidate = self.waitlist.get((candidate_id, seq.donor.organ), at)
        if candidate.status != Status.ACTIVE:
            self._log(seq, at, "OFFER_SKIPPED", candidate_id, outcome=candidate.status.value)
        else:
            self.refusals.record(candidate_id, at)
            seq.timed_out.add(candidate_id)
            self._log(seq, at, "RESPONSE", candidate_id, outcome="TIMEOUT")
        self._offer_next(seq, at)

    def respond(self, key: OfferKey, candidate_id: str, decision: str, at: datetime) -> None:
        if decision not in {"ACCEPT", "REFUSE_MEDICAL", "REFUSE_NONMEDICAL"}:
            raise ValueError(f"unknown response {decision}")
        at = utc(at)
        self.advance(at)
        seq = self._get_sequence(key)
        if not self._is_current(seq, candidate_id) or seq.deadline is None:
            if self._is_current(seq, candidate_id):
                why = "ALREADY_ACCEPTED"
            elif candidate_id in seq.timed_out:
                why = "AFTER_DEADLINE"
            else:
                why = "NOT_CURRENT_OFFER"
            self._log(seq, at, "RESPONSE_IGNORED", candidate_id, outcome=f"{why}:{decision}")
            return
        candidate = self.waitlist.get((candidate_id, seq.donor.organ), at)
        if candidate.status != Status.ACTIVE:
            self._log(seq, at, "OFFER_SKIPPED", candidate_id, outcome=candidate.status.value)
            self._offer_next(seq, at)
            return

        self._log(seq, at, "RESPONSE", candidate_id, outcome=decision)
        if decision == "ACCEPT":
            seq.deadline = None
        else:
            if decision == "REFUSE_NONMEDICAL":
                self.refusals.record(candidate_id, at)
            self._offer_next(seq, at)

    def crossmatch(self, key: OfferKey, candidate_id: str, passed: bool, at: datetime) -> None:
        at = utc(at)
        self.advance(at)
        seq = self._get_sequence(key)
        if not self._is_current(seq, candidate_id) or seq.deadline is not None:
            self._log(seq, at, "CROSSMATCH_IGNORED", candidate_id)
            return
        elapsed = at - seq.result.run_at
        self._log(seq, at, "CROSSMATCH", candidate_id, outcome="PASS" if passed else "FAIL", elapsed=elapsed)
        if not passed:
            # BR-08: up to and including exactly 4 h since the run, the next backup gets the
            # organ from the same ranking; beyond 4 h the list is re-run.
            if elapsed > BACKUP_WINDOW:
                self._log(seq, at, "RERUN", candidate_id, elapsed=elapsed)
                self._begin(seq.donor, at, previous=seq)
            else:
                self._offer_next(seq, at, offer_outcome="BACKUP_PROMOTED")
            return

        reason = self._live_reason(seq.donor, (candidate_id, seq.donor.organ), at)
        if reason is not None:
            self._log(seq, at, "OFFER_SKIPPED", candidate_id, outcome=reason)
            self._offer_next(seq, at)
            return

        organs = [seq.donor.organ]
        companion = {Organ.LIVER: Organ.KIDNEY, Organ.HEART: Organ.LUNG}.get(seq.donor.organ)
        assert seq.current is not None
        if companion is not None and seq.current.rank == 1 and self._eligible_companion(
            seq, companion, candidate_id, at
        ):
            organs.append(companion)

        for organ in organs:
            self.waitlist.set_status((candidate_id, organ), Status.TRANSPLANTED, at)
            self._used_organs.add((seq.donor.donor_id, organ))
        self.allocations.append(Allocation(at, seq.donor.donor_id, candidate_id, tuple(organs)))
        self._log(seq, at, "ALLOCATED", candidate_id, related_organs=tuple(organs))
        held = self._held_kidneys.get(seq.donor.donor_id)
        for organ in organs[1:]:
            # Record the override in the companion organ's own log, linked to its match run.
            run_number = held[1] if organ == Organ.KIDNEY and held is not None else None
            self._log_key(
                (seq.donor.donor_id, organ),
                run_number,
                at,
                "ALLOCATED",
                candidate_id,
                outcome="MULTI_ORGAN_OVERRIDE",
                related_organs=(seq.donor.organ,),
            )
        seq.current = None
        self._release_kidney(seq, at)

    def _get_sequence(self, key: OfferKey) -> _Sequence:
        if key not in self._sequences:
            raise ValueError(f"no offer sequence for {key}")
        return self._sequences[key]

    @staticmethod
    def _is_current(seq: _Sequence, candidate_id: str) -> bool:
        return seq.current is not None and seq.current.candidate.candidate_id == candidate_id
