# Ideas Backlog

Loose, unfiltered. Nothing here is committed work. Reviewed monthly —
last review 2026-07-20.

## Tooling

### Self-healing automation runner
Every automation step declares a *postcondition* rather than just running.
If the postcondition fails, the runner retries with a different strategy
(e.g. click by coordinates → click by accessibility label → keyboard path)
before giving up. Most flaky-automation pain is really "the script had one
plan and no fallback."

### Archive integrity as a first-class check
Compress → extract → hash-compare should be a single reusable verb, not
something re-implemented per project. Bonus: store the manifest of hashes
next to the archive so drift is detectable months later without the
original tree.

### Duplicate-name detector with a "why" column
Existing dupe finders tell you *that* two files share a name. Far more
useful: classify *why* — build artifact, vendored copy, backup with a
suffix stripped, genuine collision. The classification is what turns the
report into an action.

## Product

### Progress that survives a crash
Long-running agent work should be reconstructible purely from artifacts on
disk — logs, checkpoints, screenshots. If the process dies, a fresh reader
should be able to answer "what was done, what is left" without any
in-memory state. Treat the filesystem as the source of truth.

### Timestamped visual trail
Screenshot after each milestone, named `YYYYMMDD_HHMMSS__label.png`. Sorts
chronologically for free, and the label makes the trail skimmable. Cheap to
produce, disproportionately useful when something goes wrong.

## Infrastructure

- Move compaction off the write path entirely; consider a read-replica.
- Budget alerts should fire on *rate of change*, not absolute threshold.
  A bill that triples overnight matters more than one that is merely high.
- Add a "chaos Friday" where one non-critical dependency is deliberately
  made unavailable in staging.

## Wild / unvetted

- A test suite that reads the changelog and fails if a described behaviour
  has no corresponding test.
- Lint rule: any `TODO` older than 180 days is a build warning.
- Replace the on-call runbook with executable steps — if the doc cannot be
  run, it is already stale.

## Parked (good idea, wrong time)

- Full rewrite of the ingest layer in Rust. Real gains, but not while the
  latency regression is unexplained. Revisit after Q3.
- In-house feature-flag service. Buy, do not build.
