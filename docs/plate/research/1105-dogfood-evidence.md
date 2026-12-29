# Dogfood Evidence: Andrew's Own-Project PLATE Runs

- **Issue:** #1105
- **Related:** #1070, #654
- **Evidence type:** Dogfood
- **Status:** No confirmed runs recorded

## Scope and claim

This page records PLATE runs performed on repositories owned or operated by Andrew.
It is maintained as dogfood evidence, not as proof of external adoption.

Dogfood runs can support the product story, reveal friction, and provide
reproducible workflow examples. They do not establish independent proof that
PLATE works for an outside adopter.

## Adoption gate

The #1070 / #654 adoption criteria still require the external proof described in
[#1070](https://github.com/akasper/plate/issues/1070): a rehearsal followed by
1-3 independent third-party adopters completing the live flow.

The external run total remains 1-3 even when dogfood runs are present.
Dogfood evidence is additive only and must never be counted as rehearsal or as
third-party adoption.

## Recording convention

Add one row per run to the table below. A run record requires:

- **Repository:** the repository used for the run
- **Outcome:** one value from the [outcome vocabulary](#outcome-vocabulary) and
  a concise result

The following fields are optional but recommended when available:

- **Date**
- **Timing:** session time and, when measured separately, total time
- **Operator:** the person or agent operating the flow
- **Evidence:** links to issues, pull requests, logs, or a dedicated run record
- **Notes:** failures, skips, blockers, and any assistance received

### Outcome vocabulary

Use exactly one of these values:

- `completed`: the flow ran end to end
- `failed`: the flow started but ended in an error or an incorrect result
- `blocked`: the flow could not start or continue because of an unmet
  prerequisite or external dependency
- `skipped`: a planned run was deliberately not attempted; give the reason in
  Notes

Do not upgrade a synthetic, offline, or operator-assisted run into
live third-party evidence.

## Run records

| Date | Repository | Outcome | Timing | Operator | Evidence | Notes |
|---|---|---|---|---|---|---|

Rows that are inserted below this heading must describe real, verifiable runs.
The table is intentionally empty until such a run is recorded.
