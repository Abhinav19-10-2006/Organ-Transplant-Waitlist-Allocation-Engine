# PS-127 Organ Transplant Waitlist Allocation Engine

Python 3.10+ command-file engine for the course assignment. It uses the standard library and produces a JSON report with match runs, offer outcomes, and allocations. The bundled records are synthetic.

## Run the example

```sh
python3 -m ps127 \
  --candidates examples/candidates.csv \
  --donors examples/donors.csv \
  --transport examples/transport.csv \
  --events examples/events.jsonl \
  --output report.json

python3 -m unittest discover -v
```

On Windows (PowerShell), run from the repository root. PowerShell continues lines with a backtick, not a backslash:

```powershell
python -m ps127 `
  --candidates examples/candidates.csv `
  --donors examples/donors.csv `
  --transport examples/transport.csv `
  --events examples/events.jsonl `
  --output report.json

python -m unittest discover -v
```

Use a Python 3.10+ executable for both commands. Omit `--output` to print the report to stdout. The example produces these allocations in order.

| Donor | Candidate | Organs |
| --- | --- | --- |
| D-L | L-URG | Liver and kidney |
| D-H | H-LOCAL | Heart |
| D-K | K-ZERO | Kidney |

L-URG outranks L-LOCAL at MELD 35 from tier 3. H-URG passes the exact 70% weight threshold and ranks first from tier 2, then refuses. K-PAED ranks first for the O-donor kidney and times out at 11:30 UTC. The zero-mismatch recipient K-ZERO is next.

## Command-file interface

The example files give the exact headers. Times use ISO 8601 with a UTC offset, including `Z`. Commands are applied in timestamp order and file order at identical timestamps. Use one candidate row per organ listing and one donor row per donor and organ. A repeated candidate ID links multi-organ listings. Hospitals must have consistent city and zone identifiers.

- **Candidates CSV.** Include candidate ID, organ, blood group, HLA pairs at A/B/DR, age in whole years, weight in kilograms, hospital, city, zone, and listing timestamp. Optional columns provide last clinical timestamp, ACTIVE or INACTIVE initial state, dialysis days, applicable MELD or heart status, and older-donor consent. The clinical timestamp defaults to listing time and the effective timestamp is preserved in the report under `inputs.listings`. It describes the clinical data available when processing starts. A future registration should use a `LIST` command.
- **Donors CSV.** Include donor ID and organ, blood, HLA, age, weight, hospital, city, zone, and cross-clamp timestamp.
- **Transport CSV.** Supply directed routes with `from_hospital,to_hospital,minutes`. A missing same-hospital diagonal defaults to zero. Other missing routes produce an explicit exclusion.
- **Events JSON Lines.** Each object needs `command` and `at`. The fields below are additional. Blank lines and lines beginning with `#` are allowed.

| Command | Additional fields |
| --- | --- |
| `RUN` | `donor_id` |
| `LIST` | `listing` object with candidate CSV fields. The command's `at` supplies `listed_at`. |
| `STATUS` | `candidate_id`, `organ`, `status` |
| `CLINICAL` | `candidate_id`, `organ`, `updates` object with any of `meld`, `heart_status`, `dialysis_days`, `age`, `weight_kg`, `consents_to_older_donor` |
| `RELIST` | `candidate_id`, `organ`, `graft_failure` boolean |
| `RESPOND` | `donor_id`, `organ`, `candidate_id`, `decision` of `ACCEPT`, `REFUSE_MEDICAL`, or `REFUSE_NONMEDICAL` |
| `CROSSMATCH` | `donor_id`, `organ`, `candidate_id`, `passed` boolean |

An accepted offer stays pending until its cross-match command. End of file processes unanswered offers through their deadlines. The report includes the starting records, matrix, and command stream under `inputs`, the ordered `match_runs`, the timestamped `offer_log`, and the final `allocations`. Durations in JSON are objects with integer `microseconds`. Offer log entries use `run_number` to link to a match run.

Offer log events: `PRIMARY_CALLED`, `BACKUP_CALLED`, `OFFERED` (with `deadline`; outcome `BACKUP_PROMOTED` when it follows a failed cross-match within 4 h), `OFFER_SKIPPED`, `RESPONSE` (decision or `TIMEOUT`), `RESPONSE_IGNORED` (outcome `AFTER_DEADLINE`, `ALREADY_ACCEPTED` or `NOT_CURRENT_OFFER`, followed by the decision), `CROSSMATCH` (with `elapsed` since the match run), `RERUN` (with `elapsed`), `COMPANION_HELD`, `COMPANION_RELEASED`, `ALLOCATED` and `EXHAUSTED`.

## Python integration

`ps127.models` provides `Candidate`, `Donor`, `Centre`, the blood/organ/status enums, and the HLA representation. Use timezone-aware datetimes, Decimal kilograms, timedeltas for durations, and three HLA allele pairs in A, B, DR order.

```python
from ps127.matching import rank_candidates

result = rank_candidates(
    donor,
    waitlist.snapshot(run_at, donor.organ),
    {(from_hospital, to_hospital): transport_duration},
    run_at,
    penalized_candidate_ids=refusals.active(run_at),
)
```

- **Ankit's input.** Supply an effective candidate status and eligible waiting duration for each listing at the same timestamp. `Waitlist.snapshot` works on the current replay state. Replay registration, clinical, and status events first when recreating an earlier run.
- **Antony's input.** Supply the IDs under an active refusal penalty at the run timestamp. Use `result.ranked` for offer order. Each entry includes the candidate, tier, travel and projected arrival, score components, HLA mismatch count, and priority flags.
- **Reporting.** `result.skipped` carries score breakdowns and status reasons for compatible skipped listings. `result.excluded` carries the first compatibility failure in rule order. `rank` is the one-based offer position. `waitlist_position` includes compatible inactive and stale candidates. Terminal listings are kept in the report for traceability and have no position.

## Business rules and decisions to confirm against course outputs

| Rule | Implementation |
| --- | --- |
| BR-01 | ABO compatibility, identical-group priority within a tier, and both O-donor kidney exceptions. A non-O child or zero-mismatch candidate shares the O priority group. |
| BR-02 | Kidney points use completed 30-day waiting blocks, completed 90-day dialysis blocks, and six minus HLA mismatches. HLA mismatch counts unmatched donor allele copies within each locus. Liver score is MELD and MELD 35 qualifies for the override. Heart score is the clinical status number, with 1 highest priority. |
| BR-03 | Waiting accrues only during ACTIVE intervals. Clinical staleness skips offers while the listing remains active for waiting time. Graft-failure relisting through day 90 preserves prior eligible waiting and the original listing timestamp. Time between transplant and relisting is excluded. |
| BR-04 | Tiers are same hospital, city, zone, then regional. Urgent liver or heart candidates in tiers 1–3 form the first group and keep tier order within it. Projected arrival is the later of run time and cross-clamp time, plus travel. Arrival exactly at the limit is allowed. |
| BR-05 | Size bounds are inclusive. Older-donor consent applies when donor age is over 60 and candidate age is under 40. For a paediatric donor, paediatric recipients have priority within each urgency group and tier, ahead of ABO preference and score. |
| BR-06 | Score ties use clinical urgency, exact eligible waiting duration, fewer HLA mismatches, younger age, and earlier listing timestamp. Kidney has no separate urgency value in the assignment. Candidate ID makes otherwise exact ties reproducible. |
| BR-07 | First offer in each run gets 60 minutes, subsequent offers 30. Responses at the exact deadline count. Timeout and nonmedical refusal share a candidate-wide 365-day window inclusive of day 365. A qualifying refusal sets or extends the 90-day bottom-of-list penalty. |
| BR-08 | Primary and the next two candidates are called from each run. After failed cross-match through exactly four hours, the next eligible candidate from that run gets the offer, using called backups first. After four hours, a new match run refreshes the list and skips previous attempts in that sequence. Backup offers still use response and cross-match commands. The elapsed time since the run is logged on the cross-match and any rerun, and a promoted backup's offer is marked `BACKUP_PROMOTED`. |
| BR-09 | Eligible combined liver–kidney and heart–lung allocations go to the rank-one life-saving-organ recipient. The engine records the original kidney ranking and holds the companion kidney for the rank-1 liver candidate only. As soon as the liver offer moves to anyone else (refusal, timeout, skip or failed cross-match), the kidney is released for a fresh stand-alone run. The kidney's own offer log shows the hold with the candidate's kidney rank and, when the override applies, an `ALLOCATED` entry with outcome `MULTI_ORGAN_OVERRIDE` linked to the kidney match run. Lung is a companion only. In the absence of separate lung limits, the engine uses heart size and transport limits for the lung compatibility check and the heart cross-match result for the pair. |
| BR-10 | Inactive and stale listings are skipped. A listing becomes stale at 90 days without a clinical update. Delisted, deceased, and transplanted listings leave the offerable waitlist. |
| BR-11 | The report preserves initial inputs and original commands, timestamps, candidate snapshots and score components per run, exclusions and skips, outreach, offers, responses, cross-matches, and allocations. |
| BR-12 | Compatibility, status, active penalty grouping, urgency override, tier, paediatric and ABO preferences, score, full tie-break sequence, combined-organ handling, and offer execution. Active penalties demote a candidate across the entire ranked list. |

The assignment leaves the O-kidney exception group, paediatric precedence across tiers, HLA counting convention, late backup details, and companion-lung policy open to interpretation. The table records the conventions used by this implementation. The input and report layouts are provisional until the course files and expected outputs are available.
