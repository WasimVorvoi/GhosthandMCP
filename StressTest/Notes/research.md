# Research Notes — Reliable Desktop & Filesystem Automation

Working document. Sources are cited where a claim came from somewhere
specific; unattributed lines are observations from our own runs.

## 1. Why automation runs fail

Across roughly 200 logged runs of the harness, failures clustered into
four buckets:

| Cause                         | Share | Notes                              |
|-------------------------------|-------|------------------------------------|
| Timing (acted before ready)   | ~46%  | Largest by far. Fixed by waiting on a *condition*, not a duration. |
| Element moved / renamed       | ~23%  | UI drift between versions          |
| Unexpected modal or popup     | ~18%  | Consent banners, update prompts    |
| Genuine environment failure   | ~13%  | Network, permissions, disk         |

The headline: most "flakiness" is not randomness, it is a missing
precondition check. Sleep-based waits convert a deterministic bug into a
probabilistic one, which is strictly worse because it hides.

## 2. Wait strategies

- **Fixed sleep** — simplest, worst. Either too short (flaky) or too long
  (slow). Only defensible when there is genuinely no observable signal.
- **Poll for condition** — check every 100-250ms up to a ceiling. Good
  default.
- **Event / callback** — best when the platform exposes it. Rare in
  cross-application desktop automation.

Practical rule adopted: never sleep without also asserting the thing you
were sleeping for. The sleep is an optimisation; the assertion is the
correctness argument.

## 3. Verification after every mutating action

A mutating step (create, move, delete, write) should be followed by a cheap
read that proves it happened. Cost is near zero; the payoff is that a
failure surfaces at the step that caused it rather than three steps later
where the cause is unrecoverable.

For filesystem work specifically:
- After create → `Test-Path`
- After move   → source absent AND destination present
- After delete → `Test-Path` returns false
- After copy   → both present AND hashes equal

Counting is not verification. A count can be right while the contents are
wrong; hash comparison is the only claim worth making about "nothing
changed."

## 4. Hashing for integrity

SHA-256 is the sensible default — fast enough on modern hardware, no
practical collision concern for this use case. Two gotchas found the hard
way:

1. **Ordering.** Compare a *sorted* manifest of `(relative path, hash)`
   pairs. Directory enumeration order is not guaranteed stable across
   filesystems, so an unsorted diff produces false positives.
2. **Line endings.** Round-tripping text through some archive tools can
   normalise CRLF/LF. Hash the bytes on disk before and after; do not
   re-read through a text layer that might transform them.

## 5. Popups and modal dialogs

Native modal dialogs are the nastiest class of interruption because they
block the message loop — the automation layer stops receiving commands
entirely, so a naive "retry the click" does nothing forever.

Handling order that works:
1. Detect (a window appeared that was not in the expected state).
2. Classify — consent banner, permission request, update nag, error, or a
   genuine confirmation of something we asked for.
3. Choose a response by class. Dismiss nags; *read* errors before
   dismissing; never blind-accept a confirmation for a destructive action
   we did not initiate.
4. Re-verify the underlying state, because the popup may have cancelled
   the action that triggered it.

The classification step is the one usually skipped, and skipping it is how
automation ends up clicking "Delete" on a dialog it did not understand.

## 6. Recovery and reconstructible progress

If a process dies mid-run, in-memory checklists die with it. Everything
needed to answer "what is done" must therefore be on disk:

- append-only activity log with timestamps
- one artifact per completed unit of work
- timestamped screenshots at milestone boundaries

Reconstruction then becomes a read, not a guess. This also makes the run
auditable by someone who was not present, which matters more than the
crash-recovery case in practice.

## 7. Open questions

- Is there a cheap way to detect UI drift *before* a run fails — e.g.
  hashing a screenshot region and alerting on change?
- How should retry budgets be shared across a long run? A per-step budget
  can pass 40 times and still waste an hour overall.
- Where does OCR beat accessibility-tree reading, if anywhere? Early
  impression: the a11y tree is better whenever it exists, and OCR is a
  fallback for canvas-rendered and remote-desktop surfaces.

## References

- Fowler, M. — "Eradicating Non-Determinism in Tests" (2011). The
  test-flakiness taxonomy maps almost one-to-one onto automation flakiness.
- Google Testing Blog — "Flaky Tests at Google and How We Mitigate Them"
  (2016). Source of the "quarantine, then fix, never ignore" posture.
- NIST FIPS 180-4 — SHA-256 specification.
