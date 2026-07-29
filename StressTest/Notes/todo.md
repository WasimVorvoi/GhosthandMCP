# TODO

Updated 2026-07-28. Priority: P1 blocks someone else, P2 is this week,
P3 is "should happen", P4 is nice-to-have.

## In progress

- [ ] **P1** Add exponential backoff to network-dependent automation steps
      Due 2026-08-11. Blocked on nothing. Retry ceiling should be 5 with
      jitter; log every retry so flakiness is measurable afterwards.
- [ ] **P2** Write the archive integrity helper (compress → extract → hash)
      Needs a manifest format decision first. Leaning toward plain TSV:
      `sha256<TAB>relative/path`.
- [x] **P2** Stand up the directory scaffold for the automation harness
      Done 2026-07-28.
- [x] **P3** Decide screenshot naming convention
      Done — `YYYYMMDD_HHMMSS__label.png`. Sorts chronologically.

## Next up

- [ ] **P2** Duplicate-filename report across the user profile tree
      Skip permission-denied paths silently, but count them so the report
      can state its own coverage honestly.
- [ ] **P2** PDF inventory + size histogram
      Interested in whether the long tail is worth archiving off.
- [ ] **P3** Replace hardcoded paths in the harness with a config file
- [ ] **P3** Teach the runner to detect and dismiss modal dialogs
      Modal dialogs block the whole event loop — detection has to happen
      *before* the next action is dispatched, not after it times out.

## Waiting on others

- [ ] Auth v3 load test above 4k rps — waiting on Daniel's staging env
- [ ] Contrast fix on data-table variants — Tomas, due 2026-08-07
- [ ] Compaction window change result — Mei-Lin, due 2026-07-30

## Someday / maybe

- [ ] Lint rule for stale TODOs (see ideas.md)
- [ ] Executable runbooks
- [ ] Chaos Friday in staging

## Recurring

- [ ] Weekly: prune `Temp/` and verify the deletion actually happened
- [ ] Weekly: check activity log for silent failures (grep for FAIL/ERROR)
- [ ] Monthly: review ideas.md, promote or delete — no permanent limbo
