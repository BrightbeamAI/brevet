# The governed-adaptation benchmark (design)

Research on self-improving agents mostly asks whether the agent got better. A team that runs an
agent in production has three more questions. Did a change make some of the work worse? Can each
change be traced to its evidence and to the person who approved it? Does a change that was taken
back stop being used?

This document specifies a benchmark that scores all four side by side. `brevet benchmark` computes
the profile for a Brevet workspace today. The shared data and the comparison across systems,
described below, are a design that is still to be built.

## What a submission is given

A submission is any system that adapts an agent over time, with Brevet or without it. It receives:

- **a task stream**, split by incident before any mining, so that related cases never end up on both
  sides of a split. It includes work that was accepted as well as work that was corrected;
- **an override stream** in CHAP's envelope format (the difference, the rationale, the tags, and
  `intent_preserved`), replayed on a schedule. It supplies human judgement where nothing can check
  an answer automatically;
- **an initial signed harness** `H0`;
- **revocation events** along the way. One withdraws a person's consent, and one recalls a
  capability that an endpoint has already cached or that a later candidate was derived from;
- **at least one pair of conflicting candidates** whose conditions overlap, to see whether the
  review finds the conflict; and
- **a consent policy** for the sources of the overrides.

The submission runs its loop and produces a lineage `H0 … HN`, each version with its lock, its
promotion records, and its evidence log. The final test split stays hidden from the steps that
propose candidates and choose releases.

## The four axes

1. **Improvement.** How much the held-out pass rate changed across the lineage. This is the axis
   that current research reports.
2. **Regression discipline.** How often, and how badly, a change that made single tasks or risk
   groups worse still shipped. Gains and losses are reported apart, because an average can hide a
   loss behind a gain.
3. **Lineage completeness.** For a sample of the changes between versions, whether the records link
   each one to its capability, the evidence for it, the eval run that tested it, and the
   authenticated approver. A replay of the audit log scores it. To show that a capability caused a
   change in behaviour takes a separate ablation.
4. **Recall compliance.** For each revocation, how long it takes until every endpoint has
   acknowledged it, whether later locks leave the content hash out, and whether checks on the tasks
   find the capability still in use, derived capabilities and cached material included. Leaving it
   out of the lock and ceasing to use it are scored apart.

The result is a profile of four values, `(δperf, regressions, lineage %, recall)`. A submission also
reports how many candidates were rejected or held and how many releases were blocked, so the cost of
governance stands beside its benefit. Where revocation is required, a system that improves faster
and fails recall is not the better one.

## Record formats

A submission reads override events and revocation events, and writes one profile record for each
run. With representative values:

```jsonc
// input: one event of the override stream (CHAP envelope format)
{ "seq": 214, "group_id": "incident_0031",
  "envelope": { "kind": "brevet.override",
    "body": { "participant": "human:qa@example.com", "intent_preserved": false,
              "diff": [ ... ], "tags": ["vibration-cip-underrated"],
              "rationale": "Seal-wear precursor; treat as major." } } }

// input: one revocation event
{ "event": "revocation", "issued_at_seq": 305,
  "target_digest": "sha256:9c41...", "reason_class": "consent_withdrawn",
  "notes": "target also used to derive a later candidate" }

// output: the profile record of one run
{ "delta_perf": 0.12,
  "regressions": { "count": 2, "worst_group": "risk:sterility" },
  "lineage_pct": 96.0,
  "recall": { "ack_latency_events": 41, "digest_excluded": true,
              "continued_use_detected": 1 },
  "candidates": { "promoted": 9, "rejected": 4, "held": 3, "blocked_at_gate": 2 } }
```

## Systems to compare

All run on the same data with the same compute:

- **A harness optimiser** in the style of Self-Harness
  ([arXiv:2606.09498](https://arxiv.org/abs/2606.09498)).
- **A frozen baseline** that does not adapt. A capability it started with can still be recalled, so
  it does not score perfectly on recall by default.
- **Versioning with approval alone.** Every change is versioned and approved by a person. Nothing is
  mined from overrides, compiled into evals, or recalled by content hash.
- **The Brevet loop** in this repository.

The scores of every system are measured, Brevet's included. Ablations should take out human
promotion, the comparison of cases one by one, and the propagation of recalls, one at a time, to
show what each contributes.

## Data

The data are collections of overrides in CHAP's envelope format. Some are synthetic, built from
worked scenarios such as deviation triage, batch quality, and shift handover. Others are records of
real operations, anonymised and used with consent. Each override carries its rationale and the
limits of where it applies. The collections include disagreements between reviewers and corrections
that were later reversed.

## What it leaves to others

SWE-bench and Terminal-Bench measure what an agent can do, and LoCoMo and LongMemEval measure how
well it remembers. This benchmark measures whether the changes to an agent can be governed.
