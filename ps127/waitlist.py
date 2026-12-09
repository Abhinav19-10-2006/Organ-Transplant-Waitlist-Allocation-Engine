"""Maintain independent organ listings and supply snapshots at a run timestamp."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from .models import Candidate, Organ, Status, TERMINAL_STATUSES, utc


STALE_AFTER = timedelta(days=90)
GRAFT_RELIST_LIMIT = timedelta(days=90)
ListingKey = tuple[str, Organ]


@dataclass
class _Listing:
    candidate: Candidate
    registered_at: datetime
    clinical_at: datetime
    changed_at: datetime
    active_since: datetime | None

    def at(self, at: datetime) -> Candidate:
        if at < self.changed_at:
            raise ValueError("replay earlier events to obtain a historical listing snapshot")
        eligible_wait = self.candidate.eligible_wait
        if self.active_since is not None:
            eligible_wait += at - self.active_since
        status = self.candidate.status
        if status == Status.ACTIVE and at - self.clinical_at >= STALE_AFTER:
            status = Status.STALE
        return replace(self.candidate, status=status, eligible_wait=eligible_wait)


class Waitlist:
    def __init__(self) -> None:
        self._listings: dict[ListingKey, _Listing] = {}

    def register(self, candidate: Candidate, *, clinical_at: datetime | None = None) -> None:
        key = (candidate.candidate_id, candidate.organ)
        if key in self._listings:
            raise ValueError(f"listing already exists for {key}")
        if candidate.status not in (Status.ACTIVE, Status.INACTIVE):
            raise ValueError("a new listing must be ACTIVE or INACTIVE")
        listed_at = utc(candidate.listed_at)
        clinical_at = listed_at if clinical_at is None else utc(clinical_at)
        if clinical_at < listed_at:
            raise ValueError("initial clinical timestamp precedes listing")
        self._listings[key] = _Listing(
            candidate, listed_at, clinical_at, listed_at,
            listed_at if candidate.status == Status.ACTIVE else None,
        )

    def _current(self, key: ListingKey, at: datetime) -> _Listing:
        if key not in self._listings:
            raise ValueError(f"unknown listing {key}")
        listing = self._listings[key]
        if at < listing.changed_at:
            raise ValueError(f"event precedes the latest listing change for {key}")
        return listing

    def snapshot(self, at: datetime, organ: Organ | None = None) -> tuple[Candidate, ...]:
        at = utc(at)
        return tuple(
            self._listings[key].at(at)
            for key in sorted(self._listings)
            if (organ is None or key[1] == organ) and self._listings[key].registered_at <= at
        )

    def get(self, key: ListingKey, at: datetime) -> Candidate:
        at = utc(at)
        return self._current(key, at).at(at)

    def set_status(self, key: ListingKey, status: Status, at: datetime) -> None:
        at = utc(at)
        listing = self._current(key, at)
        if status == Status.STALE:
            raise ValueError("STALE is derived from the clinical update timestamp")
        if listing.candidate.status in TERMINAL_STATUSES:
            raise ValueError(f"cannot change a terminal listing {key}")
        if listing.candidate.status == status:
            return
        listing.candidate = replace(listing.at(at), status=status)
        listing.changed_at = at
        listing.active_since = at if status == Status.ACTIVE else None

    def update_clinical(self, key: ListingKey, at: datetime, **updates) -> None:
        at = utc(at)
        listing = self._current(key, at)
        if listing.candidate.status in TERMINAL_STATUSES or at < listing.clinical_at:
            raise ValueError(f"invalid clinical update time or status for {key}")
        allowed_fields = {"meld", "heart_status", "dialysis_days", "age", "weight_kg",
                          "consents_to_older_donor"}
        if not updates or not updates.keys() <= allowed_fields:
            raise ValueError("clinical update requires supported fields")
        listing.candidate = replace(listing.candidate, **updates)
        listing.clinical_at = listing.changed_at = at

    def relist(self, key: ListingKey, at: datetime, *, graft_failure: bool) -> None:
        at = utc(at)
        listing = self._current(key, at)
        candidate = listing.candidate
        if candidate.status != Status.TRANSPLANTED:
            raise ValueError("relisting requires a previous transplant")
        preserve_wait = graft_failure and at - listing.changed_at <= GRAFT_RELIST_LIMIT
        self._listings[key] = _Listing(
            replace(
                candidate,
                status=Status.ACTIVE,
                listed_at=candidate.listed_at if preserve_wait else at,
                eligible_wait=candidate.eligible_wait if preserve_wait else timedelta(0),
            ),
            at, at, at, at,
        )
