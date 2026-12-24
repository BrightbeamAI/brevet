# Glossary

These are the terms that the code, the [schemas](schemas/), [SPEC.md](SPEC.md), and the Brevet paper
use. Each entry gives the plain meaning first and the precise detail after it.

## The loop

| Term | Plain meaning | Detail |
| --- | --- | --- |
| **governed evolution loop** | The way an agent's learning is proposed, reviewed, tested, released, and taken back if need be. | It has seven stages: work, override, dream, dawn, evals, release, and recall. |
| **circadian contract** | The rule that the agent works without changing itself, and learning happens between versions. | Awake, the agent runs one release. While it sleeps, the dream cycle reads the evidence and proposes. At dawn, people decide what the next release contains. |
| **work** | The agent doing its job. | `agent.run()`. Each task and each draft is recorded, as `brevet.task` and `brevet.artefact`. |
| **draft** and **final** | The draft is what the agent produced. The final is the version a person kept. | When the two are the same, the draft was accepted as it was and there is no override. |
| **override** | An expert's correction of a draft, with the reason. | `agent.record_final()` works out the difference between draft and final line by line and records it with both texts, the expert's reason, their identity, and any tags. |
| **refining** and **substituting** override | A refining override keeps the agent's decision and changes how it is put. A substituting one reaches another decision, as when *minor* becomes *major*. | `intent_preserved` is true for a refining override and false for a substituting one, as in CHAP. Brevet compares the decision words of the two texts, such as severity labels, `approve`, or `reject`. A correction that changes none of them counts as refining. The dream cycle groups them as `soft_fail` and `hard_fail`. |
| **dream** (dream cycle) | The offline step that finds overrides that keep recurring and proposes a candidate for each group of them. | `agent.dream()` or `brevet dream`. It reads the **difference signal** Δ = enacted ⊖ specified, a structured comparison of what was done with what the signed harness specified. A group needs three overrides. One person's judgement of one task counts once. The cycle also compiles each substituting override into an eval case, and it adds only what is new. |
| **failure signature** | What the overrides of a group have in common. | φ = (cause, causal_status, mechanism). The cause is the task family, the causal status is the kind of override, and the mechanism is its first tag. Tags that say how an override arrived, such as `chap-ingest`, are skipped. Overrides without a tag form one group, and the candidate says so. |
| **candidate** | A capability the dream cycle proposed and nobody has approved. | It enters the Evidence layer of the authority ladder. |
| **dawn** (dawn gate) | The step where a named person or a mission group decides on each candidate. | `brevet dawn` or `agent.dawn()`. The outcomes are `promote`, `hold`, `reject`, and `re_elicit`, which sends it back to the experts whose overrides produced it. Each decision is a `brevet.promotion` envelope with the approver and their notes. |
| **evals** | The overrides, replayed as tests before a change ships. | `agent.evaluate()`. A case holds the task and the expert's final as the expected answer. Cases are sorted by content hash and dealt in turn into a held-in and a held-out half. They are capabilities themselves, so a case with a wrong label can be recalled. |
| **eval run** | One recorded pass over the eval cases. | A `brevet.eval_run` envelope names the cases, the scorer, the repeats, and the capabilities, harness, and manifest the agent ran with. `evaluate(baseline=True)` runs the current release, and `evaluate()` what the next one would ship. |
| **measured** and **attested** deltas | Whether the numbers behind a release come from eval runs or from a person's word. | A release bound to two eval runs is measured. Deltas given without runs are attested by the approver. Production takes measured ones, unless the manifest allows attested ones. |
| **conservative gate** | The rule that neither half of the evals may get worse, and at least one must get better. | `Δin ≥ 0 AND Δout ≥ 0 AND max > 0`, after Self-Harness. It applies to trial and production releases. A release it blocks is recorded as `brevet.gate`. Losses and gains can still cancel within one half. |
| **release** | A signed version of the agent. | `brevet release` or `agent.release()`. It lists the promoted capabilities in `capabilities.lock`, signs the manifest with Ed25519 together with the lock's digest, and records a `brevet.release` envelope with the evidence and the signing key. |
| **channel** | How widely a release is used. | On `shadow` it is watched and acts on nothing, `trial` is for limited use, and `production` for full use. |
| **rollback** | A return to an earlier release. | `brevet rollback <version>` or `agent.rollback()`. It is a new signed release that names the one it restores, with that release's manifest, harness files, and capabilities, except those recalled or decided against since. |
| **recall** | The withdrawal of a capability that proved wrong, like a product recall. | `brevet recall` or `agent.recall()`. It flags every release that shipped the capability and records the reason and what is asked of those releases (`quarantine`, `rollback`, or `re_review`). Content that was recalled stays out of later releases under any id. The reason `duplicate` withdraws one of two identical copies. |
| **recall acknowledgement** | An agent's confirmation, on the record, that a recalled capability no longer reaches it. | A `brevet.recall_ack` envelope. A wrapped agent records it with its first task after the recall, and an MCP session through `brevet_acknowledge`. A recall is complete when every agent that shipped the capability has confirmed it. |

## Capabilities and authority

| Term | Plain meaning | Detail |
| --- | --- | --- |
| **capability** (capability object) | One thing the agent learned, such as a rule, a skill, a tool binding, or an eval case. | Every kind has the same structure (content, provenance, conditions, confidence, authority, and validation state), the same path to a release, and the same way back. |
| **kind** | What sort of capability it is. | `prompt_rule`, `loop_policy`, `tool_binding`, `skill`, `eval_case`, `escalation_rule`, or `memory_fragment`, which binds a memory that Metis keeps. |
| **authority ladder** (authority layer) | How much a capability may influence the agent. | **Evidence**: none. People can read it and evals can test it. **Advisory**: it may inform drafts that a person checks. **Controlled**: it may drive actions with no person between draft and effect, and only a mission group can promote to it. Each rule an agent is given carries its layer. |
| **validation state** | Where a capability is in its life. | `captured`, `worker_confirmed`, `tier1_confirmed`, `tier2_pending`, `promoted_to_advisory`, `promoted_to_controlled`, `held`, `rejected`, `re_elicit`, `withdrawn`, `superseded`, or `expired`. The names are shared with Metis. Rejected and recalled capabilities stay on record. |
| **conditions** | Where a capability applies. | Task family, domain, model family, operating mode, role, risk class, environment, trigger, exclusions, and validity window. They are checked before anything else. A restriction (role, risk class, environment) and a trigger hold only where the task establishes them, and an exclusion found in the task's text vetoes the rule. |
| **served rules** | The governed rules an agent receives with a task. | Those of its release whose conditions match, as they were released. `runtime_safety.serve_rules` says how they reach the agent. Each task records which ones it was given. |
| **superseded** | Replaced by a newer candidate or rule drawn from the same corrections. | A candidate nobody has decided on is superseded when its group grows. A promoted rule is retired when someone promotes the one that names it in `supersedes`, and it stays in use until the next release. |
| **endogenous** and **exogenous** | Endogenous: worked out by the system from the agent's records. Exogenous: given or confirmed by a person. | Candidate rules are endogenous. They enter as hypotheses, and no machine identity can promote them. Eval cases are exogenous, since a person's final is the answer. |

## People and approval

| Term | Plain meaning | Detail |
| --- | --- | --- |
| **mission group** | The review board that answers for the agent's work: a named panel of people. | Written `mission_group:<name>`, such as `mission_group:quality_team`. Where decisions are signed, a decision it takes needs the signatures of as many members as its threshold says, which is one unless `brevet approver threshold` sets more. |
| **approver identity** | The person or group that takes a decision. | `human:<email>` or `mission_group:<name>`. Every other kind is refused, `agent:`, `model:`, and `dream:` among them. Without registered approvers, Brevet records the identity as it was given. |
| **signed approval** | A decision signed by the people it needs. | Once a workspace registers approvers, every dawn decision, release, rollback, and recall starts as a request. `brevet approve` shows the decision and signs it with a key kept outside the workspace. The decision is applied, once, when it has the signatures it needs. |
| **approver register** | The people whose signatures a workspace accepts, with their groups and thresholds. | It is on the evidence chain, as `brevet.approver` envelopes. The first approver registers themselves, and each later change needs an approver's signature. A change to a group needs the group's own quorum. |
| **consent scope** | Whose overrides the dream cycle may learn from. | `runtime_safety.dream.consent_scope`. `consented_sources_only` means the workspace owner and the people under `consented`, and `all_recorded` means everyone. When someone withdraws consent, what was built on their overrides is recalled. |

## Records

| Term | Plain meaning | Detail |
| --- | --- | --- |
| **workspace** | The folder that holds one agent's records. | `.brevet/`, beside the agent's `agent.yaml`. |
| **evidence chain** (ledger) | The record of every step, kept so that a later edit to it shows. | An append-only file, `.brevet/ledger.jsonl`, in which each envelope's hash covers the one before: `chain_hash = sha256(canonical(envelope) ‖ prev_hash)`. `brevet verify` replays it. |
| **evidence envelope** | One record on the evidence chain. | It has a kind, such as `brevet.override`, a time, a body, and the runtime that wrote it. [ABOUT.md](ABOUT.md#evidence-envelopes) lists the kinds. Envelopes follow CHAP's envelope model. |
| **anchor** | A copy of the chain's head kept outside the workspace. | Brevet writes it after every governing step, to a file on another disk or to a CHAP coordinator. A chain that no longer holds an anchored head was cut short, rewritten, or replaced, and is refused. |
| **content hash** | A short code computed from content. Any change to the content changes the code. | SHA-256. The lock records it for each capability, so an auditor can tell when content changed under the same id. |
| **capabilities.lock** | The bill of materials of one release. | It lists each capability with its kind, content hash, layer, conditions, approver, the promotion on the chain, and references to its evidence, and beside them the harness. The release signature covers the lock's digest. |
| **harness** | Everything around the model that makes it an agent. | Instructions, tools, skills, loop policy, memory, settings, and libraries. |
| **manifest** | The file that says who answers for the agent and how Brevet governs it. | `agent.yaml`, in five layers: identity and policy, prompt architecture, cognitive core, bindings, and runtime safety. Each release signs it. |
| **harness bill of materials** | The list of the parts of the harness a release runs with, each with a digest. | `harness` in `capabilities.lock`: the files named under `bindings.harness_files`, the components of the running agent, and library versions. |
| **drift** | A difference between the harness an agent runs with and the one its release locked. | Brevet checks before each run and records each new difference once, as `brevet.drift`. On trial and production, a changed file or agent component stops the run. `runtime_safety.harness` sets the policy. |
| **tool broker** (read/act contract) | The check on each of the agent's tool calls. | `bindings.tools` sorts tools into four tiers. `read` and `suggest` always run. `act` runs on trial and production. `controlled_act` runs in production, with a person's grant for each call. Once any tool is declared, one that is not is refused. |
| **model assist** | Optional help from a local language model in wording a candidate. | Off unless you ask for it. Each use is logged as `brevet.model_assist`, and its text is a draft for a person to read. |
| **CHAP mirror** | A copy of the evidence chain in a CHAP workspace. | Named by `runtime_safety.evidence.ledger`. The local chain stays the record of reference. |
