from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum


class Organ(str, Enum):
    KIDNEY = "KIDNEY"
    LIVER = "LIVER"
    HEART = "HEART"
    LUNG = "LUNG"


class Blood(str, Enum):
    O = "O"
    A = "A"
    B = "B"
    AB = "AB"


class Status(str, Enum):
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"
    STALE = "STALE"
    DELISTED = "DELISTED"
    TRANSPLANTED = "TRANSPLANTED"
    DECEASED = "DECEASED"


TERMINAL_STATUSES = frozenset({Status.DELISTED, Status.TRANSPLANTED, Status.DECEASED})
HLA = tuple[tuple[str, str], tuple[str, str], tuple[str, str]]


@dataclass(frozen=True)
class Centre:
    hospital: str
    city: str
    zone: str


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    organ: Organ
    blood: Blood
    hla: HLA
    age: int
    weight_kg: Decimal
    centre: Centre
    listed_at: datetime
    status: Status
    eligible_wait: timedelta
    dialysis_days: int = 0
    meld: int | None = None
    heart_status: int | None = None
    consents_to_older_donor: bool = False

    def __post_init__(self):
        validate_person(self.hla, self.age, self.weight_kg)
        utc(self.listed_at)
        if self.eligible_wait < timedelta(0) or self.dialysis_days < 0:
            raise ValueError("waiting time and dialysis duration must be nonnegative")
        if self.organ == Organ.LIVER and (self.meld is None or not 6 <= self.meld <= 40):
            raise ValueError("liver listings require MELD from 6 to 40")
        if self.organ == Organ.HEART and self.heart_status not in (1, 2, 3):
            raise ValueError("heart listings require status 1, 2, or 3")


@dataclass(frozen=True)
class Donor:
    donor_id: str
    organ: Organ
    blood: Blood
    hla: HLA
    age: int
    weight_kg: Decimal
    centre: Centre
    cross_clamp_at: datetime

    def __post_init__(self):
        validate_person(self.hla, self.age, self.weight_kg)
        utc(self.cross_clamp_at)


def validate_person(hla: HLA, age: int, weight_kg: Decimal) -> None:
    if len(hla) != 3 or any(len(pair) != 2 or not all(pair) for pair in hla):
        raise ValueError("HLA needs two allele labels each at A, B, and DR")
    if age < 0 or not weight_kg.is_finite() or weight_kg <= 0:
        raise ValueError("age must be nonnegative and weight must be positive and finite")


def utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("timestamps must include a UTC offset")
    return value.astimezone(timezone.utc)
