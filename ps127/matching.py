"""Compatibility, scoring, and ranking for a single offered organ."""

from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum

from .models import Blood, Candidate, Centre, Donor, HLA, Organ, Status, TERMINAL_STATUSES, utc


ABO_COMPATIBILITY = {
    Blood.O: frozenset(Blood),
    Blood.A: frozenset({Blood.A, Blood.AB}),
    Blood.B: frozenset({Blood.B, Blood.AB}),
    Blood.AB: frozenset({Blood.AB}),
}
SIZE_LIMITS = {
    Organ.HEART: (Decimal("0.70"), Decimal("1.30")),
    Organ.LIVER: (Decimal("0.8"), Decimal("1.5")),
}
ISCHEMIA_LIMITS = {
    Organ.KIDNEY: timedelta(hours=24),
    Organ.LIVER: timedelta(hours=12),
    Organ.HEART: timedelta(hours=4),
}
Transport = Mapping[tuple[str, str], timedelta]


class Reason(str, Enum):
    ORGAN_MISMATCH = "ORGAN_MISMATCH"
    ABO_INCOMPATIBLE = "ABO_INCOMPATIBLE"
    SIZE_OUT_OF_RANGE = "SIZE_OUT_OF_RANGE"
    OLDER_DONOR_CONSENT_REQUIRED = "OLDER_DONOR_CONSENT_REQUIRED"
    MISSING_TRANSPORT_TIME = "MISSING_TRANSPORT_TIME"
    COLD_ISCHEMIA_LIMIT = "COLD_ISCHEMIA_LIMIT"
    INACTIVE = "INACTIVE"
    STALE = "STALE"
    DELISTED = "DELISTED"
    TRANSPLANTED = "TRANSPLANTED"
    DECEASED = "DECEASED"


@dataclass(frozen=True)
class Score:
    total: int
    hla_mismatches: int
    wait_points: int | None = None
    dialysis_points: int | None = None
    hla_points: int | None = None
    meld: int | None = None
    heart_status: int | None = None


@dataclass(frozen=True)
class Compatibility:
    tier: int
    transport_time: timedelta | None = None
    projected_arrival: datetime | None = None
    reason: Reason | None = None


@dataclass(frozen=True)
class Match:
    candidate: Candidate
    compatibility: Compatibility
    score: Score | None = None
    reason: Reason | None = None
    active_penalty: bool = False
    urgency_override: bool = False
    waitlist_position: int | None = None
    rank: int | None = None


@dataclass(frozen=True)
class MatchResult:
    donor: Donor
    run_at: datetime
    ranked: tuple[Match, ...]
    skipped: tuple[Match, ...]
    excluded: tuple[Match, ...]


def geographic_tier(donor: Centre, recipient: Centre) -> int:
    if donor.hospital == recipient.hospital:
        return 1
    if donor.city == recipient.city:
        return 2
    if donor.zone == recipient.zone:
        return 3
    return 4


def hla_mismatches(donor: HLA, recipient: HLA) -> int:
    return sum(
        sum((Counter(donor_pair) - Counter(recipient_pair)).values())
        for donor_pair, recipient_pair in zip(donor, recipient)
    )


def compatibility(
    donor: Donor,
    candidate: Candidate,
    transport: Transport,
    run_at: datetime,
    *,
    heart_lung: bool = False,
) -> Compatibility:
    run_at = utc(run_at)
    cross_clamp = utc(donor.cross_clamp_at)
    tier = geographic_tier(donor.centre, candidate.centre)
    companion = heart_lung and donor.organ == Organ.LUNG and candidate.organ == Organ.LUNG
    if candidate.organ != donor.organ or (donor.organ == Organ.LUNG and not companion):
        return Compatibility(tier, reason=Reason.ORGAN_MISMATCH)
    if candidate.blood not in ABO_COMPATIBILITY[donor.blood]:
        return Compatibility(tier, reason=Reason.ABO_INCOMPATIBLE)
    policy_organ = Organ.HEART if companion else donor.organ
    if policy_organ in SIZE_LIMITS:
        minimum, maximum = SIZE_LIMITS[policy_organ]
        if not minimum * candidate.weight_kg <= donor.weight_kg <= maximum * candidate.weight_kg:
            return Compatibility(tier, reason=Reason.SIZE_OUT_OF_RANGE)
    if donor.age > 60 and candidate.age < 40 and not candidate.consents_to_older_donor:
        return Compatibility(tier, reason=Reason.OLDER_DONOR_CONSENT_REQUIRED)

    route = (donor.centre.hospital, candidate.centre.hospital)
    duration = transport.get(route, timedelta(0) if tier == 1 else None)
    if duration is None:
        return Compatibility(tier, reason=Reason.MISSING_TRANSPORT_TIME)
    if duration < timedelta(0):
        raise ValueError(f"negative transport duration for {route}")
    arrival = max(run_at, cross_clamp) + duration
    reason = None
    if arrival - cross_clamp > ISCHEMIA_LIMITS[policy_organ]:
        reason = Reason.COLD_ISCHEMIA_LIMIT
    return Compatibility(tier, duration, arrival, reason)


def score_candidate(donor: Donor, candidate: Candidate) -> Score:
    mismatches = hla_mismatches(donor.hla, candidate.hla)
    if candidate.organ == Organ.KIDNEY:
        waiting = candidate.eligible_wait // timedelta(days=30)
        dialysis = candidate.dialysis_days // 90
        hla = 6 - mismatches
        return Score(waiting + dialysis + hla, mismatches, waiting, dialysis, hla)
    if candidate.organ == Organ.LIVER and candidate.meld is not None:
        return Score(candidate.meld, mismatches, meld=candidate.meld)
    if candidate.organ == Organ.HEART and candidate.heart_status is not None:
        return Score(candidate.heart_status, mismatches, heart_status=candidate.heart_status)
    raise ValueError("scoring requires a kidney, liver, or heart listing")


def _urgency(score: Score) -> int:
    if score.meld is not None:
        return score.meld
    if score.heart_status is not None:
        return -score.heart_status
    return 0


def _rank_key(donor: Donor, entry: Match) -> tuple:
    candidate = entry.candidate
    score = entry.score
    assert score is not None
    blood_priority = candidate.blood == donor.blood
    if donor.organ == Organ.KIDNEY and donor.blood == Blood.O:
        blood_priority = blood_priority or candidate.age < 18 or score.hla_mismatches == 0

    return (
        entry.active_penalty,
        not entry.urgency_override,
        entry.compatibility.tier,
        donor.age < 18 and candidate.age >= 18,
        not blood_priority,
        score.total if donor.organ == Organ.HEART else -score.total,
        -_urgency(score),
        -candidate.eligible_wait,
        score.hla_mismatches,
        candidate.age,
        utc(candidate.listed_at),
        candidate.candidate_id,
    )


def rank_candidates(
    donor: Donor,
    candidates: Iterable[Candidate],
    transport: Transport,
    run_at: datetime,
    *,
    penalized_candidate_ids: Collection[str] = (),
) -> MatchResult:
    """Rank snapshots for one organ and retain explanations for every supplied listing."""
    if donor.organ not in ISCHEMIA_LIMITS:
        raise ValueError("independent match runs support kidney, liver, and heart")
    run_at = utc(run_at)
    penalized = frozenset(penalized_candidate_ids)
    ranked, skipped, excluded, compatible = [], [], [], []
    for candidate in sorted(candidates, key=lambda listing: (listing.candidate_id, listing.organ)):
        check = compatibility(donor, candidate, transport, run_at)
        if check.reason is not None:
            excluded.append(Match(candidate, check, reason=check.reason))
            continue

        score = score_candidate(donor, candidate)
        urgency_override = check.tier <= 3 and (
            (score.meld is not None and score.meld >= 35) or score.heart_status == 1
        )
        reason = None if candidate.status == Status.ACTIVE else Reason(candidate.status.value)
        entry = Match(
            candidate,
            check,
            score,
            reason,
            candidate.candidate_id in penalized,
            urgency_override,
        )
        if candidate.status in TERMINAL_STATUSES:
            skipped.append(entry)
        else:
            compatible.append(entry)

    compatible.sort(key=lambda entry: _rank_key(donor, entry))
    for position, entry in enumerate(compatible, start=1):
        entry = replace(entry, waitlist_position=position)
        if entry.reason is None:
            ranked.append(replace(entry, rank=len(ranked) + 1))
        else:
            skipped.append(entry)

    return MatchResult(
        donor,
        run_at,
        tuple(ranked),
        tuple(skipped),
        tuple(excluded),
    )
