# Brevet Specification (draft 0.5)

The JSON Schemas in [`schemas/`](schemas/) define Brevet's records. This document states the rules a
conforming deployment enforces around them. MUST, SHOULD, and MAY have their usual meaning in
standards. [GLOSSARY.md](GLOSSARY.md) gives the plain meaning of each term. This repository is the
reference implementation, and ABOUT.md shows how each control is switched on, in
[Signed approvals](ABOUT.md#signed-approvals) and
[Running in production](ABOUT.md#running-in-production).

## 1. Objects

| Object | Schema | Role |
| --- | --- | --- |
| Capability object | `capability_object.schema.json` | One thing the agent learned |
| Agent manifest | `agent_manifest.schema.json` | The harness as signed data, in five layers |
| Capabilities lock | `capabilities_lock.schema.json` | The bill of materials of one release: its capabilities and its harness |
| Release record | `release_record.schema.json` | One step in the lineage of an agent |
| Recall notice | `recall_notice.schema.json` | The withdrawal of one capability |

A **capability object** extends the tuple that Metis uses for tacit fragments, ⟨content, provenance,
conditions, confidence, authority, validation state⟩, with a `kind`:
`prompt_rule | loop_policy | tool_binding | skill | eval_case | escalation_rule | memory_fragment`.
The names of the authority layers, validation states, revocation states, and source pathways are
those of Metis, so fragments and capabilities work together without translation. For a
`memory_fragment`, Metis stays the system of record, and Brevet records the binding.

## 2. Authority invariants (MUST)

1. **I1. Evidence never acts.** A capability with `authority_layer=evidence` MUST NOT appear in a
   lock, influence retrieval, or shape behaviour. It exists for review.
2. **I2. No self-authorisation.** Promotion, which is any step that raises `authority_layer`, MUST
   be attributable to a human or a mission group. Implementations MUST refuse decisions under any
   other kind of identity, `agent:*`, `model:*`, and `dream:*` among them. A deployment that claims
   separation of authority MUST also authenticate the identity, and MUST keep the process that
   proposes from holding the means to approve. Signed approvals (section 2.1) do this.
3. **I3. Endogenous quarantine.** A capability with `source_pathway=endogenous` MUST enter at the
   Evidence layer as a hypothesis, and no automated step of the process that proposed it may promote
   it. Endogenous candidates SHOULD meet a higher bar of evidence than exogenous material, and
   reviewers SHOULD check them against judgements that people made themselves.
4. **I4. Controlled means change control.** Promotion to `controlled` MUST be a decision of a
   mission group, and of the one the manifest names where it names one. It SHOULD refer to formal
   change control. Only `controlled` capabilities may shape tool use that acts.
5. **I5. Rejection keeps the record.** Rejected and held capabilities MUST stay stored as governed
   evidence with their lineage.

### 2.1 Signed approvals

A workspace that has a registered approver requires signatures. From then on:

- Every dawn decision, release, rollback, and recall MUST carry signatures by registered approver
  keys that meet the decider's threshold: the person named, or as many members of the mission group
  as its threshold says. A decision without them MUST grant nothing, wherever it appears.
- A signature MUST cover the whole decision. For a promotion that is the outcome and layer, the
  content hash, the kind, the digest of the conditions, the notes, and the rules it replaces. For a
  release it is the lock's digest, the manifest's hash, the channel, and the eval evidence.
- A signed request MUST name the evidence chain it was made on, MUST be applied at most once, and
  MUST NOT be applied after it was closed. Closing a request that has signatures is recorded as a
  `brevet.request` envelope.
- An approver MUST be shown what they sign, drawn from the payload the signature covers, before they
  sign it.
- An approver's private key MUST be out of reach of the agent, and SHOULD be encrypted with a
  passphrase.

The register of approvers is on the evidence chain:

- The first approver registers themselves. Every later change MUST be signed by an approver already
  registered, and a new key MUST sign its own registration.
- No member acting alone may weaken a mission group. To change its threshold, add or remove a
  member, or replace a member's key MUST take the group's own threshold of signatures, counted over
  its members before the change, or all of them where fewer remain. To found a further group MUST
  take the threshold of a group that exists.
- An approver MAY withdraw their own key at any time, except the last active approver.
- A register change MUST name the state of the register it was requested for, which is the last
  change applied, and MUST apply to that state alone.
- Approver keys SHOULD be checked against an identity source the organisation trusts, such as an
  OpenSSH allowed-signers file or the keys a code host publishes. Where a source is configured, a
  key it does not list MUST be refused.

## 3. Conditions-first retrieval (MUST)

The conditions of a capability are evaluated before any semantic or similarity ranking, and a
capability whose conditions do not match the task is withheld.

- A condition that restricts a capability to a role, a risk class, or an environment, and a trigger,
  MUST hold only where the task establishes it. An unknown value is no match.
- An exclusion found in the task's context vetoes the capability.
- A capability outside its validity window (`valid_from`, `valid_until`) MUST NOT be served. A bound
  that cannot be read counts as outside it, and SHOULD be refused at the dawn gate.
- Where a case is close to the conditions and outside them, a deployment SHOULD escalate to a
  person.

## 4. The circadian contract

- **Work.** The runtime executes one signed manifest version. Outside the `shadow` channel it MUST
  refuse a manifest that is unsigned or does not match its hash. A working agent MUST NOT change its
  own harness, its lock, or the authority of a capability.
- **Dream.** Offline, the dream cycle computes the difference signal `Δ = enacted ⊖ specified` over
  matched episodes (traces and overrides against the signed harness and the procedures), groups the
  differences that recur by failure signature, and proposes candidates. The failure signature is
  `φ = (cause, causal_status, mechanism)`. The cause is the override's task family, the causal
  status is its kind (`hard_fail` for a substituting override, `soft_fail` for a refining one), and
  the mechanism is its first descriptive tag. One person's judgement of one task MUST count once in
  a group, however often it was recorded. A candidate MUST record the traces and overrides behind it
  and how many there are. A model MAY help to word a candidate, local by default. Each use MUST be
  logged, and its output treated as a draft.
- **Dawn.** A human or a mission group reviews each candidate and decides
  `promote | hold | reject | re_elicit`. Every decision is an evidence envelope.

## 5. Evals and the gate

Regression suites are compiled from the overrides. A substituting override
(`intent_preserved=false`) yields a regression case whose expected outcome is the person's final. A
refining override MAY yield a rubric case, and this repository compiles none. Eval cases are
capability objects and carry provenance.

Before a release outside shadow, the candidate set MUST pass the conservative gate:

    Δ_held_in ≥ 0  AND  Δ_held_out ≥ 0  AND  max(Δ_held_in, Δ_held_out) > 0

A gain in one half never makes up for a loss in the other. Gains and losses can still cancel within
a half, so a deployment SHOULD also compare the results case by case for the cases it wants to
protect.

- Eval results MUST be bound to the candidate set, cases, scorer, and configuration being released.
  A release bound to two runs takes its deltas from them. The 'before' run MUST have evaluated the
  current release, and the 'after' run the capabilities, harness, and manifest being released, both
  on the same cases with the same scorer and repeats.
- Deltas given without runs MUST be recorded as attested, with the approver who attests them, and a
  delta that was not given MUST NOT be recorded as one. Production releases SHOULD require measured
  runs.
- An evaluation MUST NOT call tools that act.
- Stochastic evaluation SHOULD aggregate over repeats.
- A release the gate blocks SHOULD be recorded, so the cost of governance can be seen.

## 6. Releases

A release:

1. resolves the promoted capabilities into a lock, in which each entry has a `content_hash`, a
   `conditions_digest`, its approver, and the promotion it rests on;
2. signs the manifest together with the lock's digest, with Ed25519 over an agreed canonical
   encoding that leaves the signature out (RFC 8785 for interoperability; this repository uses
   compact JSON with sorted keys, which matches RFC 8785 except for some forms of floating-point
   numbers);
3. records a release envelope with `rollback_to` and the signing key.

Channels SHOULD progress `shadow → trial → production`. A version of an agent MUST be released once.

**What a lock holds.** Every capability in it MUST match a promotion that counts on the evidence
chain, in its content, kind, conditions, and layer. A capability that is marked promoted anywhere
else MUST NOT be locked. The lock SHOULD also hold the harness: a digest for each file, agent
component, and library version that shapes the release, with the sources taken in `harness_sources`.

**What an agent runs.** Outside the shadow channel, an agent MUST run only the latest release on the
evidence chain. The manifest's hash MUST equal that release's `manifest_hash`, its signature MUST
verify against the signing key the release recorded, and the lock's digest MUST equal the manifest's
`release.lockfile_hash`. A lock that is missing MUST NOT read as an agent without a release.

**Drift.** Before each run, the harness SHOULD be compared with the locked one. A difference is
recorded once as a `brevet.drift` envelope. Outside the shadow channel, a changed file or agent
component MUST stop the run unless `runtime_safety.harness.on_drift` is `record`. A policy value
that is not recognised MUST be treated as `block`.

**What an agent is served.** A rule served to an agent MUST match its lock entry's `content_hash`
and `conditions_digest`. A released rule that is switched off without a recall or a decision on the
evidence chain MUST be withheld and reported.

**Rollback.** A rollback MUST be a new signed release that names the release it restores
(`restores`). It carries that release's manifest content, harness, and capabilities, with the layer
and conditions they had, except those recalled or decided against since. A release that says it is a
rollback and carries anything else MUST be refused. Implementations SHOULD archive each release (its
manifest, its lock, and the content of the harness files it names) so it can be restored.

## 7. Recall

A recall notice revokes one capability by id and content hash, lists every release whose lock
contains that content, and records the action asked for: `quarantine | rollback | re_review`.

- After a recall, the capability MUST NOT be released or served, and its content hash MUST be left
  out of every later lock, so the same content cannot return under a new id.
- A recall whose `reason_class` is `duplicate` withdraws one of several identical copies and leaves
  the content to the others. It MUST be refused unless another active capability holds the same
  content.
- The decision and the affected releases MUST be reconstructible from the evidence chain.
- Every serving point, such as a wrapped agent or an assistant's session, MUST acknowledge a recall
  that affects its release with a `brevet.recall_ack` envelope, once the capability no longer
  reaches the agent. An agent that may hold the rule from earlier work SHOULD be told to stop
  applying it.
- An agent whose rules the serving point cannot withhold MUST NOT run outside shadow while its
  release ships the recalled capability.
- A recall is complete when every agent that shipped the capability has acknowledged it.
- Capabilities derived from a recalled one SHOULD be traced through their provenance and reviewed.

## 8. Evidence

The envelopes are `brevet.task`, `brevet.artefact`, `brevet.override`, `brevet.candidate`,
`brevet.model_assist`, `brevet.promotion`, `brevet.eval_run`, `brevet.gate`, `brevet.release`,
`brevet.recall`, `brevet.recall_ack`, `brevet.approver`, `brevet.request`, `brevet.drift`,
`brevet.tool_call`, and `brevet.consent`. They are append-only and linked by
`sha256(canonical(envelope) ‖ prev_hash)`, and anyone who holds the chain can replay it.

- **The chain decides.** A decision MUST be recorded on the chain before it takes effect anywhere
  else, and a store or file that disagrees with the chain MUST be brought level with it. No decision
  may be recorded on a chain that does not replay or does not hold its anchored heads.
- **Every envelope has an id of its own.** A decision whose id is missing, or appeared earlier on
  the chain, MUST NOT count.
- **Records are judged by the rules they were written under.** Each envelope SHOULD name the runtime
  that wrote it (`runtime`). From the first envelope written by a version on, the rules of that
  version MUST hold for everything after it.
- **Anchors.** Replay detects an edit that breaks the chain. To detect one that was cut short,
  rewritten, or replaced, its head SHOULD be anchored outside the workspace after every governing
  envelope, in a file the agent cannot write or a CHAP coordinator's audit log. Each anchor names
  the chain it belongs to and is signed with the workspace key. Verification MUST fail when the
  chain no longer holds an anchored head.
- **CHAP.** Envelopes are CHAP-compatible. Where a live CHAP coordinator is configured, the
  workspace SHOULD mirror every envelope it writes there. The local chain remains the copy that can
  be verified offline. Of the reviews recorded in CHAP, only those a person decided may be taken as
  overrides.

## 9. Consent

Where provenance includes material from people, such as overrides, whisper responses, or traces of
their work, consent follows the Metis consent record: attribution mode, visibility, and withdrawal.
The dream cycle MUST NOT learn from overrides outside the manifest's consent scope. Withdrawal MUST
be honoured by recall: the person's overrides stop counting, and every capability built on them is
recalled with the reason class `consent_withdrawn`.

## 10. Tools

The manifest declares the agent's tools in four tiers, the read/act contract.

- `read` and `suggest` tools are always allowed.
- `act` tools MUST NOT run on the shadow channel.
- `controlled_act` tools MUST run only in production, and only with a grant by a human or a mission
  group for that call.
- Once any tool is declared, a tool that is not declared MUST be refused, and a name that matches
  several tiers takes the strictest.
- The channel counts for the manifest of the latest release. A manifest that was edited or never
  released MUST be held to shadow.
- An agent SHOULD NOT run with a tool whose calls cannot be checked, unless the tool is declared
  under `read` or `suggest`.
- Refusals and every call to an `act` or `controlled_act` tool SHOULD be recorded as
  `brevet.tool_call` envelopes, with the grantor where there is one.
- Budgets in `runtime_safety.loop.budgets` SHOULD cap the tool calls and tool errors of a task.
