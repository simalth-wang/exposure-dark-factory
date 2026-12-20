# FACTORY.md

## Overview

This factory is a three-seat band in Band Desktop that builds a backend
service stage by stage: it plans a stage, implements it, and
independently checks the result before the next stage is dispatched.
The mandates in `mandates/` describe only how each seat works — what it
owns, how it hands off, and what makes it reject work — so the same
factory can be pointed at a different problem. The task-specific
specification enters only through the per-stage dispatch in the room.

Design choices, briefly:

- **Three seats, one job each.** Planning, building, and checking are
  separate seats so that the seat verifying a stage is never the seat
  that wrote it. A builder's self-check is treated as a claim, not as
  evidence; the stage is only considered independently verified when
  the checker seat has re-run the checks against the committed
  revision and reported a verdict.
- **One harness, one model for all seats.** Every seat runs the same
  harness and model (below). The separation between seats comes from
  their mandates, not from different models.
- **Stage folders are cumulative and frozen.** Each stage is a complete
  service in its own folder (`stage-1/` … `stage-4/`), copied forward
  and extended for the next stage. Earlier folders are not changed
  once a later stage is under way.
- **Evidence travels with the handoff.** Handoffs carry the complete
  task, and the builder posts the full committed revision in the room,
  so the checker verifies exactly the code that was committed.

## Seats

| Seat | Role | Owns |
|---|---|---|
| planner2 | Planning / coordination | Breaking a dispatched stage into work items, assigning them to the other seats by `@handle`, carrying the complete task and spec in every handoff, and reporting the stage outcome. |
| builder2 | Implementation | Writing the service code for the current stage folder, committing it, posting the full committed revision in the room, and fixing what the checker rejects. |
| checker2 | Independent verification | Re-running the checks against the committed revision from the complete requirements in the handoff, reporting pass/fail with evidence, and rejecting work that does not meet the spec. |

All three seats run:

```text
Harness: OpenCode
Model: DeepSeek-V4.1-Flash
Provider: AMD Token Factory
```

Each mandate file in `mandates/` (`planner2.md`, `builder2.md`,
`checker2.md`) starts with those same `Harness:` / `Model:` /
`Provider:` lines. No reasoning-effort setting is declared, because
none was recorded for these seats.

## How a stage runs

1. The human dispatches one stage: the task, that stage's spec, the
   result-repository path, and the folder the stage belongs in.
2. planner2 splits the stage into work items and hands them to
   builder2 with the complete task text, addressing seats by their
   literal `@handle`s.
3. builder2 implements in the stage folder, commits, and posts the
   full committed revision in the room, together with its own
   self-check results.
4. checker2 independently verifies the committed revision against the
   complete requirements and reports a verdict with evidence. Rejected
   work goes back to builder2 through the room; the fix is committed
   and checked again.
5. Only after the stage is final is the next stage dispatched, to be
   built by copying the previous folder forward and extending the copy.

In practice this run also needed human recovery messages after
infrastructure failures (see "Failure handling and recovery"); those
messages are part of the room log and are not hidden here.

## What the factory produced

All four stages were committed to the result repository. Verification
status differs per stage and is stated exactly as it stood at
packaging time; a builder self-check is never reported below as
independent verification.

- **Stage 1** — commit `91ad101`. Independently verified by checker2:
  shipped sample checks 8/8, simulator-seed checks passed, a
  156-check edge suite passed, and concurrency, kill-9 recovery, and
  import checks all passed.
- **Stage 2** — commit `50cc9ff`. builder2's self-check reported the
  sample checks passing 12/12 and the Stage 1 regression checks
  passing 8/8. checker2's independent verification was interrupted
  mid-run by a daemon crash (below) and produced no final verdict.
  Stage 2 is therefore **not** independently verified.
- **Stage 3** — commit `81ce2ad`. checker2 reported the sample checks
  at 5/6 with two concrete reproductions; a fix was then committed.
  builder2 reported the Stage 1–3 sample checks passing 8/12/6 after
  the fix. A final checker2 verdict on the fixed revision was not on
  record at packaging time, so Stage 3 is not claimed as
  independently verified either.
- **Stage 4** — commit `e18e5b1`. builder2 reported the Stage 4 sample
  checks passing 6/6 and the Stage 1–3 sample checks passing 8/12/6.
  checker2's full verdict was still pending at packaging time.

No final `harness run --all --mode isolated` result from a fresh clone
is claimed: that run had not been completed when this file was
written.

### Docker verification gap

Docker was not installed on the machine the band ran on, so no stage
folder has been verified by building its `Dockerfile` and running the
container the way judges will. All checks reported above were run
without that container build. This is the largest known packaging
risk: a `Dockerfile` or `RUN.md` defect would first be found by the
judges. Container verification is **not** claimed anywhere in this
submission.

## Costs and time

### Model spend

The seats' model access (DeepSeek-V4.1-Flash via AMD Token Factory,
hosted; no local hardware) is metered in provider points (pts)
against a daily quota of 5 pts.

| Stage | Model spend |
|---|---|
| Stage 1 | ≈ 0.25 pts |
| Stage 2 | not read from the provider — unknown |
| Stage 3 | not read from the provider — unknown |
| Stage 4 | not read from the provider — unknown |
| Total | unknown (only Stage 1 was read) |

No pts-to-currency conversion is claimed, because none was verified
from the provider. Whether the daily quota ever throttled the run was
not recorded; no quota pause is claimed or ruled out here.

### Usage reporting for OpenCode seats

`python -m harness usage` reads only Claude Code and Codex session
logs, so these OpenCode seats do not appear in `usage.json`; their
usage is reported in this file instead, as the participant guide
allows.

- Model: DeepSeek-V4.1-Flash, via AMD Token Factory.
- Spend: pts per stage, in the table above (Stage 1 only; the rest
  were not read and are not estimated).
- Tokens: per-seat/per-stage token counts were not obtained from
  OpenCode or the provider, so none are reported.
- `usage.json` was generated with
  `python3 -m harness usage ~/workspace/band-work --out <result-repo>/usage.json`
  (run under a virtualenv providing the harness's `httpx`
  dependency), scoping the workspace argument to the factory's own
  directory. It counted 0 Claude Code / Codex sessions, as expected:
  the factory seats ran on OpenCode, which `harness usage` does not
  read. The factory's usage is the pts table above.

### Time

Per-stage wall-clock times were not extracted from the room log for
this file, so none are reported rather than estimated. The run
spanned 2026-12-19 into the following night (CST), including the
infrastructure outages below, which count toward delivery time.

## Failure handling and recovery

### How bad work is caught

The checker seat is the quality gate: it verifies the builder's
committed revision independently, from the complete requirements, and
its verdict — not the builder's self-check — decides whether a stage
is independently verified. Two concrete instances from this run:

- Stage 2's builder self-check was green (sample 12/12, Stage 1
  regression 8/8) but, because checker2's verification was
  interrupted, the stage was recorded as unverified rather than
  passed on the builder's word.
- On Stage 3, checker2 found the sample checks at 5/6 and supplied
  two reproductions; the fix was committed as part of `81ce2ad`, after
  which builder2 reported the Stage 1–3 samples passing 8/12/6.

### Infrastructure failure: repeated daemon crashes

On 2026-12-19 the Band daemon crashed and restarted multiple times —
at about 20:20, 22:28, and 00:22 CST, among others. Stated plainly:

- The first crash interrupted checker2's independent verification of
  Stage 2 mid-run; no final Stage 2 checker verdict was produced.
- After each restart the seats sat idle and did not resume on their
  own; each time, a further human dispatch was needed to wake them.
  For this, human close-out / final-report recovery messages were
  sent into the room. That is human input beyond the original stage
  dispatches, and the room log shows it.
- Work already committed to the result repository was not lost;
  recovery continued from the committed state rather than from any
  seat's memory of uncommitted work, and the remaining stages were
  dispatched and committed after recovery.
- Exact outage durations and whether any seat session/context was
  lost were not measured, so they are not reported here.

### Other failure modes and limits

- **No container verification** (see above): a `Dockerfile` or
  `RUN.md` defect would only be found by the judges.
- **Daily points quota:** model access is capped at 5 pts/day. When
  the quota is exhausted the factory cannot call the model; the only
  options are to wait for the reset or stop and report. Whether this
  bound the run is unrecorded (above).
- **Incomplete independent verification:** Stages 2–4 lack a final
  checker2 verdict on record at packaging time (interrupted, not
  recorded after the fix, and pending, respectively). Their sample
  results above are builder-reported claims.

## Standing the factory up again

Another team should be able to reproduce this factory from
`mandates/` plus this file:

1. Install Band Desktop and create three seats with distinct
   identities, named for the three roles (planning, building,
   checking). Confirm direct `@handle` messages reach each seat and
   each seat can reply.
2. Configure every seat on the OpenCode harness with
   DeepSeek-V4.1-Flash served through AMD Token Factory (or substitute
   another harness/model and update the mandate header lines to match
   what actually runs). Keep provider credentials outside the result
   repository and its history.
3. Give each seat the mandate file named after it from `mandates/`,
   starting with its `Harness:` / `Model:` / `Provider:` lines.
   Mandates must stay generic: no track-specific endpoints, field
   names, or error codes.
4. Create a fresh, empty result repository; give the band its
   **absolute** path (seats work in their own sandboxes and a relative
   path can create a repository only one seat can see). Start with
   empty agent memory.
5. Dispatch stages one at a time, in order, each dispatch carrying the
   task and that stage's spec. Each stage extends a copy of the
   previous stage's folder; earlier folders stay frozen once the next
   spec is open. Expect that a daemon restart leaves seats idle until
   the next dispatch; budget human recovery messages for that, and
   record them honestly.
6. Check each stage with the harness, and run the final check the way
   judges will:

   ```sh
   python -m harness run --track exposure --repo <result-repo> --stage <N> \
     --mode isolated --out <checks-dir>/s<N>-final
   python -m harness check <result-repo> --track exposure
   ```

   This needs Python 3.12+, Git, the harness dependencies
   (`httpx`, `playwright`, `pytest`), a running Docker daemon, and
   Playwright Chromium on the checking machine. Install Docker before
   the run, not after — this run did not, and container verification
   is the gap it left.
7. At the end, download the full room session from the Band console as
   `room.json`, generate `usage.json`, and report OpenCode usage in
   this file as described above. Scope the `usage` workspace argument
   so unrelated sessions that merely name the same workspace are not
   swept into the file.

## room.json redaction note

`room.json` is the full Band session export. Before publishing, two
credential-shaped values were redacted in place: 39 occurrences of a
local egress-proxy URL credential (from environment dumps in tool
output) and 10 occurrences of a local test-service ops token. No other
content was changed. Bearer tokens remaining in the file are the
service's own test fixtures (e.g. `ops-token` variants) used against
localhost during checking.
