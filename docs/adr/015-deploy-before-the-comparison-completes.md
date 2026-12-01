# ADR 015 — Deploy before the comparison completes

**Status:** Accepted (owner, 2026-11-30). The owner made the decision and asked for it to be recorded (issue #48); it takes effect when the owner merges the pull request that adds this record.
**Date:** 2026-11-30
**Amends:** [RFC v0.3](../rfc/AI-Briefing-RFC-v0.3.md) §12, the M1 and M2 rows, and the M2 gate in the [milestone plan](../planning/milestones.md). It changes one thing: what must be true before the first deployment to the Pi. [ADR-008](008-pi-operations-and-security.md) is unchanged.

## Context

RFC §12 and the milestone plan make deployment wait for all ten M1 criteria. Seven are build criteria, checked by tests. Three need elapsed time: a pipeline briefing and a baseline digest stored for 14 consecutive days, a blind preference recorded on each, and an exit report with the owner's decision to proceed.

The reason for the wait was sound: the product's claim is that the pipeline beats a single prompt (RFC §1.1), and the comparison is the evidence. Deploying first means the briefing reaches the morning email before that evidence exists.

On 2026-11-30 all twelve M1 issues were merged and the seven build criteria pass. The owner decided not to wait a further 14 days. The owner is the only reader, can judge each morning's email directly, and the consumer rules already keep the existing email intact when the briefing is missing, stale or invalid (RFC §8.3).

## Decision

### What the first deployment needs

The owner authorises the first deployment when all of these hold:

1. M1 build criteria 1 to 7 pass.
2. The host inventory is recorded, and the data directory is on reliable storage that is not the boot microSD (ADR-008; open question Q1).
3. An off-device backup destination exists and a restore from it has succeeded (ADR-008; open question Q2).
4. Email placement is decided (open question Q4).
5. Tracing is left disabled, or MLflow client compatibility is known (plan item 0.12).

M1 validation criteria 8 to 10 are no longer a condition of deployment.

### The comparison still runs

- The 14-day blind comparison runs after deployment, on the deployed system: a pipeline briefing and a baseline digest each day, and a recorded blind preference.
- Its result still decides whether the pipeline is kept or simplified. That decision moves from "before deployment" to "after 14 days of use". The M1 exit report is written then.
- M1 is complete when criteria 8 to 10 are met, as before. M1 and M2 now overlap.

### What may follow the first deployment

- **The feedback path** (RFC §8.4). Until it exists the email carries no feedback link, so the choice of feedback authentication (open question Q5) does not hold up the first deployment. It is decided before the feedback page is built.
- **The MLflow tracer.** Tracing stays disabled until it exists.
- **Degraded-briefing behaviour beyond what M1 built** (RFC §7.3). Until it is complete, a morning on which the budget or the provider fails may produce no export for the day, and the email is then sent with its existing content only.

These remain part of M2. Its exit criteria are unchanged; they are met after the first deployment, not before it.

### What does not change

- Every safeguard in ADR-008: storage, the nightly off-device snapshot, a tested restore before first real use, container limits and privileges, and no automatic deployment.
- The owner deploys by hand. No agent deploys, or touches the Pi or the Home System repository.
- The consumer rules of RFC §8.3, including that briefing content never enters the Home Assistant integration's model prompt.
- The briefing is a section added to the existing email (ADR-006). It does not replace the email.

## Risk accepted

The email carries the briefing before there is measured evidence that it is better than a single-prompt digest. If the comparison later favours the baseline, some weeks of deployment work will have been spent on a pipeline that is then simplified. What bounds this: the comparison still runs and its result is still acted on; the deployment work (image, timers, backup, consumer contract) is needed by a simplified pipeline as well; and the cost is capped in code at the monthly budget either way.

A second, smaller risk: preferences recorded after deployment come from a reader who has already seen the pipeline's briefing in that morning's email. The comparison is less blind than planned. The exit report says so, and the owner may choose to compare before opening the email.

## Alternatives considered

| Alternative | Why not |
|---|---|
| Keep the 14-day gate | The owner would wait two weeks to use a system whose build criteria already pass, with the existing email protected by the consumer rules either way |
| Shorten the gate to a few days | Too few preferences to mean anything, and still a wait |
| Drop the comparison | It is the only evidence for the product's central claim. Running it after deployment costs one model call and one manual step a day |
| Deploy on the development machine first | Home Assistant reads the export from a directory on its own host (ADR-006); a second machine needs a new transport |

## Consequences

- M2 preparation and deployment proceed now. The M2 issues are in the `M2 Delivery` milestone.
- The baseline has to run on the deployed system for the comparison to continue (issue #57 makes it a stage of the daily run).
- The milestone plan's M1 gate, overlap table and M2 deployment gate are read with this record.
- RFC §12's M2 row, "deployment needs the owner's authorisation after the M1 and safeguard gates pass", now reads "after the M1 build criteria and the safeguard gates pass".

## Acceptance checks

- The milestone plan's deployment gate lists the five conditions above and no longer names M1 criteria 8 to 10.
- The plan still lists the comparison, the exit report and the owner's keep-or-simplify decision as M1 validation criteria.
- ADR-008 is unchanged by the pull request that adds this record.

## Revisit when

The comparison favours the baseline; the owner stops recording preferences, so that the comparison cannot finish; or a second reader is added, which would make an unmeasured briefing someone else's problem too.
