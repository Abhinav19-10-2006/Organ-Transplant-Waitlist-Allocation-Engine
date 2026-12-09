"""Read command files and emit a reproducible JSON allocation report."""

import argparse
import csv
import json
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import Any

from .models import Blood, Candidate, Centre, Donor, HLA, Organ, Status, utc
from .offers import OfferEngine
from .waitlist import Waitlist


_ROW_ERRORS = (AttributeError, KeyError, TypeError, ValueError, OverflowError, DecimalException)


@dataclass(frozen=True)
class InitialListing:
    candidate: Candidate
    clinical_at: datetime


def _timestamp(value: str) -> datetime:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return utc(datetime.fromisoformat(value))


def _boolean(value: str | bool) -> bool:
    if type(value) is bool:
        return value
    if value.lower() in ("true", "false"):
        return value.lower() == "true"
    raise ValueError(f"expected true or false, got {value!r}")


def _integer(value: int | str) -> int:
    if type(value) not in (int, str):
        raise ValueError(f"expected an integer, got {value!r}")
    return int(value)


def _required(row: dict[str, str], name: str) -> str:
    try:
        value = row[name].strip()
    except KeyError:
        raise ValueError(f"{name} is required") from None
    if not value:
        raise ValueError(f"{name} is required")
    return value


def _centre(row: dict[str, str]) -> Centre:
    return Centre(*(_required(row, name) for name in ("hospital", "city", "zone")))


def _hla(row: dict[str, str]) -> HLA:
    pairs = []
    for locus in ("a", "b", "dr"):
        first, second = _required(row, f"hla_{locus}").upper().split("/")
        pairs.append((first.strip(), second.strip()))
    return pairs[0], pairs[1], pairs[2]


def _candidate(row: dict[str, str]) -> InitialListing:
    listed_at = _timestamp(_required(row, "listed_at"))
    clinical_at = _timestamp(row["clinical_at"]) if row.get("clinical_at") else listed_at
    return InitialListing(
        Candidate(
            candidate_id=_required(row, "candidate_id"),
            organ=Organ(_required(row, "organ").upper()),
            blood=Blood(_required(row, "blood").upper()),
            hla=_hla(row),
            age=_integer(_required(row, "age")),
            weight_kg=Decimal(_required(row, "weight_kg")),
            centre=_centre(row),
            listed_at=listed_at,
            status=Status((row.get("status") or "ACTIVE").upper()),
            eligible_wait=timedelta(0),
            dialysis_days=_integer(row.get("dialysis_days") or 0),
            meld=_integer(row["meld"]) if row.get("meld") not in ("", None) else None,
            heart_status=_integer(row["heart_status"]) if row.get("heart_status") not in ("", None) else None,
            consents_to_older_donor=_boolean(row.get("consent_older_donor") or False),
        ),
        clinical_at,
    )


def _donor(row: dict[str, str]) -> Donor:
    return Donor(
        _required(row, "donor_id"),
        Organ(_required(row, "organ").upper()),
        Blood(_required(row, "blood").upper()),
        _hla(row),
        _integer(_required(row, "age")),
        Decimal(_required(row, "weight_kg")),
        _centre(row),
        _timestamp(_required(row, "cross_clamp_at")),
    )


def _route(row: dict[str, str]) -> tuple[tuple[str, str], timedelta]:
    microseconds = Decimal(_required(row, "minutes")) * 60_000_000
    if not microseconds.is_finite() or microseconds < 0 or microseconds != microseconds.to_integral_value():
        raise ValueError("transport minutes must be nonnegative and represent whole microseconds")
    route = _required(row, "from_hospital"), _required(row, "to_hospital")
    return route, timedelta(microseconds=int(microseconds))


def _read_csv(path: Path, parse):
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        fields = reader.fieldnames
        if not fields or len(fields) != len(set(fields)):
            raise ValueError(f"{path}: expected unique CSV headers")
        for row in reader:
            try:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError("row does not match header")
                yield parse({key: value.strip() for key, value in row.items()})
            except _ROW_ERRORS as exc:
                raise ValueError(f"{path}:{reader.line_num}: {exc}") from exc


def _read_commands(path: Path):
    with path.open(encoding="utf-8-sig") as source:
        for line_number, line in enumerate(source, 1):
            if line.strip() and not line.lstrip().startswith("#"):
                yield line_number, line


def _dispatch(engine: OfferEngine, command: dict[str, Any]) -> None:
    action = command["command"].upper()
    at = _timestamp(command["at"])
    if action == "RUN":
        engine.start(_required(command, "donor_id"), at)
    elif action == "LIST":
        engine.advance(at)
        listing = _candidate({**command["listing"], "listed_at": at.isoformat()})
        engine.waitlist.register(listing.candidate, clinical_at=listing.clinical_at)
    elif action in {"STATUS", "CLINICAL", "RELIST"}:
        engine.advance(at)
        key = _required(command, "candidate_id"), Organ(_required(command, "organ").upper())
        if action == "STATUS":
            engine.waitlist.set_status(key, Status(command["status"].upper()), at)
        elif action == "RELIST":
            engine.waitlist.relist(key, at, graft_failure=_boolean(command["graft_failure"]))
        else:
            fields = dict(command["updates"])
            for field in ("meld", "heart_status", "dialysis_days", "age"):
                if field in fields:
                    fields[field] = _integer(fields[field])
            if "weight_kg" in fields:
                fields["weight_kg"] = Decimal(str(fields["weight_kg"]))
            if "consents_to_older_donor" in fields:
                fields["consents_to_older_donor"] = _boolean(fields["consents_to_older_donor"])
            engine.waitlist.update_clinical(key, at, **fields)
    elif action in {"RESPOND", "CROSSMATCH"}:
        key = _required(command, "donor_id"), Organ(_required(command, "organ").upper())
        candidate_id = _required(command, "candidate_id")
        if action == "RESPOND":
            engine.respond(key, candidate_id, command["decision"].upper(), at)
        else:
            engine.crossmatch(key, candidate_id, _boolean(command["passed"]), at)
    else:
        raise ValueError(f"unknown command {action}")


def run_files(candidates: Path, donors: Path, transport: Path, events: Path) -> dict[str, Any]:
    waitlist = Waitlist()
    initial = tuple(_read_csv(candidates, _candidate))
    for listing in initial:
        waitlist.register(listing.candidate, clinical_at=listing.clinical_at)
    donor_offers = tuple(_read_csv(donors, _donor))
    routes = {}
    for route, duration in _read_csv(transport, _route):
        if route in routes:
            raise ValueError(f"{transport}: duplicate directed route {route}")
        routes[route] = duration
    engine = OfferEngine(waitlist, donor_offers, routes)

    commands = []
    for line_number, line in _read_commands(events):
        try:
            command = json.loads(line)
            _dispatch(engine, command)
            commands.append(command)
        except _ROW_ERRORS as exc:
            raise ValueError(f"{events}:{line_number}: {exc}") from exc
    engine.finish()
    return {
        "inputs": {
            "listings": [asdict(listing) for listing in initial],
            "donors": [asdict(donor) for donor in donor_offers],
            "routes": [
                {"from_hospital": origin, "to_hospital": destination, "duration": duration}
                for (origin, destination), duration in sorted(routes.items())
            ],
            "commands": commands,
        },
        "match_runs": [
            {"run_number": run_number, **asdict(result)}
            for run_number, result in enumerate(engine.match_runs, start=1)
        ],
        "offer_log": [asdict(entry) for entry in engine.audit],
        "allocations": [asdict(entry) for entry in engine.allocations],
    }


def _encode(value):
    if isinstance(value, datetime):
        return utc(value).isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, timedelta):
        return {
            "microseconds": value // timedelta(microseconds=1),
        }
    raise TypeError(f"cannot serialize {type(value).__name__}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run PS-127 organ allocation commands")
    for name in ("candidates", "donors", "transport", "events"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--output", type=Path, help="write the JSON report to this path")
    args = parser.parse_args(argv)
    try:
        report = run_files(args.candidates, args.donors, args.transport, args.events)
        output = json.dumps(report, default=_encode, indent=2) + "\n"
        if args.output is None:
            sys.stdout.write(output)
        else:
            args.output.write_text(output, encoding="utf-8")
    except (OSError, ValueError, KeyError, csv.Error) as exc:
        parser.exit(2, f"ps127: {exc}\n")
    return 0
