# Frozen legacy case contracts

These fixtures preserve the records consumed by the legacy planning/hash and
case-action wire tests. The recording plan retains the exact request and
decision that omitted an explicitly requested source. The tests replay that
decision and verify that the planner requests and cites the required source.
The retention sample freezes the original title, case key and seven version
fields used by the review, restricted database and browser tests. Its source
keys are JSON pointers into the historical input, including the parse snapshot.
The source Git objects and SHA256 values are recorded
in `provenance.json`; the original historical reports remain untouched.

Only the selected record groups are exported. Four historical `lease_token`
values are consistently replaced with deterministic synthetic UUIDs. They are
fixture identifiers with no runtime authority. All other selected keys and
values, including null/false/zero, versions, plan inputs, creation hashes and
business arguments, match the source records exactly. No passwords, API keys,
authorization headers or live credentials are included.

These are static contract fixtures, not evidence that current services or
production runs have passed.
