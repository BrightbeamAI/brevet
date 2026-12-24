# About Brevet

This page explains how Brevet works and how to use it. The [README](README.md) is the short version,
the [glossary](GLOSSARY.md) defines every term, and [SPEC.md](SPEC.md) sets out the rules any
implementation must follow.

- [Why Brevet exists](#why-brevet-exists)
- [The governed evolution loop](#the-governed-evolution-loop), with
  [a worked example](#the-worked-example)
- [Connect an agent](#connect-an-agent)
- [Signed approvals](#signed-approvals)
- [The harness under change control](#the-harness-under-change-control)
- [Running in production](#running-in-production)
- [The MCP server](#the-mcp-server), [commands](#commands), and [settings](#settings-in-agentyaml)
- [Working with CHAP](#working-with-chap), and [where Brevet fits](#where-brevet-fits)
- [What Brevet stores](#what-brevet-stores-and-where), its [envelopes](#evidence-envelopes), and
  [the repository](#how-the-repository-is-organised)

## Why Brevet exists

Organisations know how to manage change when people learn on the job. Someone who wants to change
how a task is done writes the change down. A named person approves it, the procedure gets a new
version number, and a bad change is rolled back. With these steps in place, people can trust a
procedure without knowing everyone who had a hand in it.

AI agents learn on the job too. They save memories, add skills, and edit their own instructions, and
nobody signs any of it off. Brevet gives an agent's learning the steps that a team's procedures
already have. It works beside the framework that runs the agent, and keeps the records.

## The governed evolution loop

| Stage | What happens | Who acts | Recorded as |
| --- | --- | --- | --- |
| **Work** `run()` | The agent drafts under one release. | the agent | `brevet.task`, `brevet.artefact` |
| **Override** `record_final()` | An expert corrects the draft. The difference and the reason make the override. | an expert | `brevet.override` |
| **Dream** `dream()` | Overrides that keep recurring become candidate rules, and each changed decision becomes an eval case. | Brevet | `brevet.candidate` |
| **Dawn** `dawn()` | Each candidate is promoted, held, rejected, or sent back to the experts. | a named person or a mission group | `brevet.promotion` |
| **Evals** `evaluate()` | The overrides replay as tests of what the next release would ship. | Brevet | `brevet.eval_run` |
| **Release** `release()` | Promoted capabilities ship in a signed release with its `capabilities.lock`. | a named person or a mission group | `brevet.release` |
| **Recall** `recall()` | A capability is withdrawn, and every release that shipped it is flagged. | a named person or a mission group | `brevet.recall` |

The names follow a day. Awake, the agent works under one release and leaves itself as it is.
Overnight, the dream cycle reads what the day's overrides have in common. At dawn, people review
what it proposed, and what they promote reaches the agent in the next release. The specification
calls this the circadian contract.

### Overrides

Brevet works an override out from two texts, the agent's draft and the version a person kept, so
nobody fills in a form. The person adds a reason and, where it helps, tags.

A **refining** override keeps the agent's decision and changes its wording. A **substituting** one
reaches another decision, as when *minor* becomes *major*. Brevet tells them apart by decision words
such as `minor`, `approve`, or `escalate`. When the draft and the final hold different ones, the
override is substituting.

### The dream cycle

Overrides belong to one group when they share a task family, a kind, and a first tag. When a group
holds three, the cycle proposes a candidate rule that quotes the reviewers' newest reasons. One
person's judgement of one task counts once. Saving the final again revises that judgement.

The cycle adds only what is new, so it can run every night:

- A candidate that nobody has decided on is replaced when its group gains a correction.
- After a promotion, a rejection, or a recall, the group needs three new corrections before Brevet
  proposes again.
- A candidate drawn from the same group as a promoted rule names that rule. Promoting the new one
  retires the old one, so a lesson is served once.

Each substituting override also becomes an eval case, with the expert's final as the expected
answer. The cases wait at dawn behind the rules, because a label can be wrong, and one decision can
cover them all.

`brevet dream --assist ollama` lets a local model word the candidates. What it writes is a draft,
each use is logged, and Brevet falls back to its own wording when no model answers.

### Dawn

`brevet dawn` shows the text of every rule that waits, where it applies, and what it rests on. A
person decides on it, or a mission group does.

| Outcome | What it does |
| --- | --- |
| `promote` | The capability ships in the next release |
| `hold` | It leaves the queue until its group gains a correction. `brevet dawn --set-aside` still lists it |
| `reject` | It is closed. The evidence chain keeps the candidate, the decision, and the notes given with it |
| `re_elicit` | It leaves the queue too, for you to ask the experts whose overrides produced it |

### The authority ladder

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/levels-dark.svg">
    <img src="docs/assets/levels-light.svg" alt="The authority ladder. Evidence holds candidates with no operational authority. Promotion at the dawn gate by a named human raises a capability to Advisory, where it may inform drafts that a human still checks. Promotion by the mission group raises it to Controlled, where it may drive actions directly. A recalled capability leaves future releases, and every release that shipped it is flagged." width="860">
  </picture>
</p>

Every capability holds one layer of authority. It enters at **Evidence**, where people can read it
and evals can test it. Promotion raises it to **Advisory**, where it may inform what the agent
drafts for a person to check. **Controlled**, where it may drive actions directly, needs a promotion
by a mission group, and by the one `identity_policy.mission_group` names where the manifest names
one.

Only identities written `human:<email>` or `mission_group:<name>` can decide. Brevet refuses every
other kind, `agent:`, `model:`, and `dream:` among them.

### The worked example

[examples/pump_vibration.py](examples/pump_vibration.py) runs the README's example from the first
override to the recall. Running it prints:

```text
1. Work and override: 4 overrides recorded from 5 drafts (1 draft accepted as it was).
2. Dream: 1 candidate capability, Evidence layer (no authority yet):
   In equipment_triage work tagged 'vibration-during-cleaning', reviewers changed the
   agent's decision 4 times. Follow their decision when the same situation comes up.
   Their reason: Vibration during cleaning is an early sign of seal wear.
3. Dawn: rejected an approval from dream:nightly (machine identities cannot promote).
   Dawn: mission_group:quality_team promoted the rule and the 4 eval cases compiled with it to Advisory.
4. Evals: 0/4 passed before, 4/4 after. Conservative gate: pass.
5. Release: 0.2.0 signed; capabilities.lock lists 5 promoted capabilities and their approver.
6. Recall: capability recalled; releases flagged: 0.2.0.
7. Verify: evidence chain intact.
   Records are in <temporary folder>
```

## Connect an agent

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wrap-dark.svg">
    <img src="docs/assets/wrap-light.svg" alt="brevet.wrap(agent) places the agent, unchanged, inside four records: the signed manifest, the hash-linked evidence chain, the dawn gate, and capabilities.lock." width="860">
  </picture>
</p>

`brevet.wrap()` works out from the object which framework built it. The framework keeps running the
agent.

| Framework | How to wrap it |
| --- | --- |
| LangGraph | `brevet.wrap(compiled_graph)` |
| Claude Agent SDK | `brevet.wrap(sdk_client)` |
| DeepAgents | `brevet.wrap(deep_agent)` |
| AutoGen (AgentChat) | `brevet.wrap(agent_or_team)` |
| LlamaIndex | `brevet.wrap(agent_or_engine)` |
| Pydantic AI | `brevet.wrap(pydantic_agent)` |
| Google Agent Development Kit | `brevet.wrap(runner)` |
| CrewAI | `brevet.wrap(crew)` |
| OpenAI Agents SDK | `brevet.wrap(agent)` |
| any Python function | `brevet.wrap(fn)` |

No framework is a dependency of Brevet. Another framework needs one adapter class:

```python
@brevet.register_adapter("myfw", prefixes=("myfw",))
class MyAdapter(brevet.BaseAdapter):
    def invoke(self, task, context):
        return self.target.do(task), [{"step": "do"}]
```

### The manifest

`agent.yaml`, the manifest, says who answers for the agent and how Brevet governs it.
`brevet init --owner human:alice@example.com` writes one beside a new `.brevet/` folder, the
workspace. Without one, `brevet.wrap()` writes a starter manifest inside the workspace. A manifest
needs only the settings you want to change:

```yaml
agent: equipment_triage
identity_policy:
  owner: human:alice@example.com
  mission_group: mission_group:quality_team
bindings:
  harness_files: [prompts/, skills/]
  tools:
    read: [search]
    act: [open_ticket]
```

A release writes the version, the channel, and the signature into the file, and keeps your comments.
[Settings in agent.yaml](#settings-in-agentyaml) lists what Brevet acts on. Keep one agent in a
folder, since agents in the same folder share its `capabilities.lock`.

### Channels

| Channel | What it is for | What changes |
| --- | --- | --- |
| `shadow` | Watching a version beside the work | Tools that act are refused. A release needs no eval evidence, and the agent also runs before its first release |
| `trial` | Limited use | The release must pass the conservative gate, and the agent runs only that release |
| `production` | Full use | As trial. The gate's numbers must come from eval runs, and `controlled_act` tools may run |

On trial and production, a wrapped agent runs only the latest release on its evidence chain. The
manifest must be the one released, with a signature that verifies against the key on the chain, and
the lock must be the one the release names. An edit made since, a manifest signed again, an older
release put back, and a new agent name without a release each stop the agent. A running agent picks
up a release that another process made at its next task.

### The rules an agent receives

With each task, a wrapped agent receives the governed rules of its release, on every channel. Brevet
first checks the evidence chain, its anchors, the release's approvals, and the lock, and it serves
each rule as it was released. When a check fails, an agent on trial or production stops. On shadow
it runs without the rules and warns you.

A function that takes a context argument finds the rules in `context["brevet"]["rules"]`. Every
other agent gets them as a block before the task text. `runtime_safety.serve_rules` sets this to
`context`, `prompt`, or `none`.

A rule is served only inside its validity window and only where its conditions match the task. Its
scope (task family, domain, model family, operating mode) counts where the task states it. A
restriction (role, risk class, environment) and a trigger hold only where the task establishes them,
so a rule for high-risk work is left out of a task whose risk is unknown. An exclusion found in the
task's text vetoes the rule. Pass these conditions with the task:

```python
agent.run("Pump P-301: vibration high during cleaning", task_family="equipment_triage",
          context={"role": "reliability_engineer", "risk_class": "high"})
```

Each task records which rules it was given.

## Signed approvals

Anyone can type an identity such as `human:alice@example.com`, and so can an agent that calls
Brevet's tools. Signed approvals prove who decided. Once a workspace registers its first approver,
every dawn decision, release, rollback, and recall must be signed with a key that no agent holds.

```console
brevet approver add --identity human:alice@example.com --group mission_group:quality_team
brevet dawn --decide cap_123:promote --approver mission_group:quality_team
brevet approve req_7f3a9c2e41d0
```

- **Keys belong to people.** `brevet approver add` creates an Ed25519 key, encrypted with a
  passphrase, in `~/.config/brevet/approvers/`, outside every workspace. With `--ssh-key` a person
  uses their own Ed25519 SSH key, which must have a passphrase too. That needs
  `pip install "brevet[ssh]"`.
- **Anyone may ask, and an approver signs.** An agent can request a decision over MCP. Nothing
  changes until the people it needs have run `brevet approve`. The command shows the whole decision,
  such as the text of a rule or what a release would change, and then asks for the passphrase.
  `--all` goes through the requests that wait for you, and `--decline` closes one.
- **A signature covers one decision, on one chain, once.** For a promotion it covers the
  capability's content, kind, and conditions, and the rules it replaces. For a release it covers the
  lock, the manifest, and the eval evidence. If any of these changes after signing, the decision is
  refused.
- **A mission group decides through its members.** A decision taken as `mission_group:<name>` needs
  one member's signature, or as many as `brevet approver threshold` sets.
- **The register is on the evidence chain.** The first approver registers themselves. Each later
  change needs an existing approver's signature, and a new key signs its own registration.
  `brevet verify` replays the register and checks every signature against it as it stood then. A
  decision without the signatures it needs counts for nothing.
- **No member alone can weaken a group.** To change its threshold, add or remove a member, or
  replace a member's key takes the group's own quorum, and to found another group takes the quorum
  of one that exists. An approver can withdraw their own key, except the last approver. Once a group
  has fewer members than its threshold, those who remain can change it.

After you register the first approver, make a signed release. From then on, agents on trial and
production run, and every agent is served, only releases that carry the signatures.

Register at least two approvers, so that one can replace the other's lost key. In a group, set the
threshold below the number of members, because a group that needs everyone cannot replace a lost
key.

### Whose key it is

Name a source your organisation already trusts, and Brevet checks each key against it when a person
registers, in `brevet approver list`, and in `brevet verify`:

```yaml
runtime_safety:
  approvals:
    allowed_signers: ./allowed_signers   # an OpenSSH allowed-signers file, as git uses
    github: true                         # the key must be one GitHub publishes for the person
    github_org: example-org              # and the account a public member of this organisation
```

With `github`, each approver names their account through `--github`. Brevet reads this block from
the released manifest, so a change to it counts once it is released. To set the source from outside
the workspace, put the same settings in `~/.config/brevet/approvals.yaml`, or name an
allowed-signers file in `BREVET_ALLOWED_SIGNERS`. Where the manifest is neither beside the workspace
nor inside it, name it with `--manifest-path`.

## The harness under change control

The harness is everything besides the learned capabilities that decides what the agent does: its
instructions, skills, tools, settings, and libraries. A release locks a digest of each part it can
see beside the capabilities. The content itself stays out of the lock.

- **Files you name** under `bindings.harness_files`: prompts, skills, tool code, `CLAUDE.md`, an MCP
  configuration. Hidden files count, and so do folders reached through a link. `.brevet/`, `.git/`,
  `node_modules/`, and folders named `venv` or `.venv` are left out. A release names every pattern
  that matches no file.
- **The running agent**, as far as its object shows it: code, instructions, model, settings, tools
  with their schemas and functions, MCP servers, sub-agents, and graph structure. The values a
  function closes over and the attributes of an object of your own class count as they were when the
  agent was wrapped. API keys and tokens count by name, so a new one is no change. Name the files
  that define prompts and tools a framework keeps out of sight, as a compiled graph can.
- **Library versions**: Brevet, Python, and the framework's packages. Framework code is recorded by
  name, so an upgrade shows here. Any other code, your installed packages included, is hashed.

```yaml
bindings:
  harness_files: [prompts/, skills/, CLAUDE.md, .mcp.json]
runtime_safety:
  harness:
    on_drift: block                  # a changed file or agent component stops the run
    env: record                      # a changed library version is recorded
    ignore: ["agent:state:run_id"]   # a value that differs with every start of the program
```

A release made in Python with `agent.release()` locks all three. `brevet release` and the MCP server
cannot see the running agent. They lock the files you name and carry over what the last release from
Python locked of the agent, so the lock of a first release made there lists files alone, or nothing
where you name none. Release a change to the agent's own code from Python.

Before each run, the wrapped agent takes the same inventory and compares it with its release. A
difference is called drift, and each new one is recorded once as `brevet.drift`. The settings above
are the defaults for trial and production, and an `on_drift` or `env` that Brevet does not recognise
blocks. On shadow, drift is recorded and the agent runs. So does `agent.evaluate()`, since
evaluating a change is how it earns a release. `brevet harness` and `brevet_harness` show what the
release locked and which of the files you named have changed.

## Running in production

### Releases bound to their evals

`agent.evaluate(baseline=True)` runs the eval cases against the current release, and
`agent.evaluate()` against what the next one would ship. Each run records the cases, the scorer, the
repeats, and the capabilities, harness, and manifest it ran with. A release bound to two runs takes
its numbers from them:

```python
before = agent.evaluate(baseline=True)
after = agent.evaluate()
agent.release(to_version="0.2.0", channel="trial", approver="human:qa@example.com",
              evals=(before, after))
```

The release is refused when the first run evaluated something other than the current release, or the
second something other than what this one locks. In a terminal, `brevet evals` lists the runs and
`brevet release --eval-before <run> --eval-after <run>` binds them.

Cases are sorted by content hash and dealt in turn into a held-in and a held-out half. The
**conservative gate** passes when neither half got worse and at least one got better. Losses and
gains can still cancel within a half, so look at the cases that failed as well. The default scorer
passes an answer that holds the same decision words as the expert's final.
`agent.evaluate(scorer=...)` takes your own.

Without runs, give both deltas yourself. They are recorded as attested by the approver, and
production accepts them only where the manifest sets `runtime_safety.evals.allow_attested`. A
release that the gate blocks is recorded as `brevet.gate`.

Declare the agent's tools before you evaluate it. The [broker](#the-tool-broker) then refuses every
tool that acts, whatever the channel, so an evaluation performs nothing. It runs the wrapped object
itself, so an agent that keeps a history between tasks also keeps what it was given there. Wrap a
separate instance to evaluate such an agent.

### Rollback

Each release leaves a copy of its manifest, its lock, and every harness file it named in the
workspace. `brevet rollback 0.2.0 --approver human:qa@example.com`, `agent.rollback()`, and
`brevet_rollback` return the agent to it as a new signed release:

- The manifest, the files, and their modes come back. The capabilities come back as that release
  shipped them, with their layer and conditions, except those recalled or decided against since.
- The new release names the version it restores. It runs on that release's channel or a lower one.
- A file added since then stops the rollback unless `--remove-added` sets it aside. An edit that is
  in no release is set aside before the file is replaced. Set-aside files stay in the workspace.
- Code outside the named files comes back from version control. The drift check holds the agent
  until it matches.

### Recalls confirmed where agents run

A recalled rule leaves the next task of a running agent. That task tells the agent to stop applying
the rule, in case it still holds it from earlier, and records a `brevet.recall_ack`. With
`serve_rules: none`, Brevet cannot withhold the rule. On trial and production such an agent then
refuses to run until a release leaves the capability out.

In an MCP session, `brevet_active` lists recalled rules, and the assistant confirms them with
`brevet_acknowledge`. `brevet recalls` shows each recall and the agents that have still to confirm
it.

A recall withdraws the content under every id that has it. To remove one of two identical copies,
recall it with `--reason-class duplicate`, and the other keeps serving.

### The tool broker

The manifest declares the agent's tools in four tiers, and the broker checks each call against them:

```yaml
bindings:
  tools:
    read: [search, "mcp__github__get_*"]   # always allowed
    suggest: [draft_reply]                 # always allowed
    act: [send_email]                      # on trial and production
    controlled_act: [issue_refund]         # in production, with a person's grant for each call
runtime_safety:
  loop:
    budgets: {max_tool_calls: 40, max_tool_errors: 5}   # for each task
```

Declaring one tool switches the broker on. From then on it refuses a tool that no tier declares, and
a tool that several tiers match takes the strictest. The channel counts for a released manifest, so
an edited or unreleased one is held to shadow. A refusal goes back to the model, which carries on.
Refusals and calls to `act` and `controlled_act` tools are recorded as `brevet.tool_call`, with the
person who granted the call.

The broker reaches the tools of all the frameworks above, those of sub-agents, teams, and MCP
servers included, and any agent with a `tools` list. A tool that the model's provider runs is out of
its reach. The agent runs with one only if it is declared under `read` or `suggest`. `@agent.tool`
guards functions in your own code, and `brevet.wrap(..., grantor=...)` supplies the grants.

In Claude Code, register `brevet hook` as the PreToolUse and the PostToolUse hook. It applies the
tiers and the channel of the latest release, asks you before a `controlled_act` call, and refuses
any call it cannot check, as when the evidence chain does not verify. There `max_tool_calls` counts
for the whole session.

### An anchored evidence chain

Replaying the chain finds any edit that breaks a link. A chain that was cut short, rewritten, or
replaced as a whole replays cleanly, so Brevet can also write its head to anchors outside the
workspace after every governing step:

```yaml
runtime_safety:
  evidence:
    anchors:
      - file:/Volumes/audit/brevet-anchors.jsonl   # another disk, or a synced folder
      - chap:wsp_audit@https://chap.example.org    # a CHAP coordinator's audit log
```

`BREVET_ANCHORS` and `~/.config/brevet/anchors` add anchors from outside the workspace, where an
agent that can rewrite the workspace cannot remove them. Each anchor names the workspace by an
identity kept in `~/.config/brevet/workspaces.json`, so a replaced workspace is caught under any
agent name.

Wrapped agents, the Claude Code hook, `brevet_active`, and `brevet verify` refuse a chain that no
longer holds its anchored heads, and no decision is recorded on it. When you add an anchor to a
workspace that has history, run `brevet anchor` once. A head that could not be written waits in the
workspace and goes with the next one, and `brevet verify` says how many steps are waiting.

### Consent

`runtime_safety.dream.consent_scope: consented_sources_only`, which `brevet init` writes, lets the
dream cycle learn from the workspace owner and the people listed under `consented`, and from nobody
until one of them is named. `all_recorded`, the default without the setting, learns from every
override.

`brevet consent withdraw --participant human:rev@example.com --issued-by human:qa@example.com` stops
learning from a person and recalls every capability built on their overrides. Where decisions are
signed, it asks for the signatures on those recalls.

### The governed-adaptation profile

`brevet benchmark` scores a workspace on the four axes of [BENCHMARK.md](BENCHMARK.md): improvement,
regression discipline, lineage completeness, and recall compliance. It counts the candidates
promoted, rejected, and held, and the releases the gate blocked, beside them.

## The MCP server

`brevet mcp` serves the loop to any MCP client, such as Claude Desktop, Claude Code, or Cursor.
Create the workspace first, then point `BREVET_HOME` at the folder that holds `agent.yaml` and
`.brevet/`, since a client may start the server from any directory:

```console
uvx brevet init --directory ~/my-agent --owner human:alice@example.com
```

```json
{"mcpServers": {"brevet": {
  "command": "uvx", "args": ["brevet", "mcp"],
  "env": {"BREVET_HOME": "/Users/alice/my-agent"}}}}
```

| Tool | What it does |
| --- | --- |
| `brevet_active` | Serves the governed rules of the latest release, after the checks below, and lists recalled ones |
| `brevet_acknowledge` | Confirms that the session stopped applying recalled rules |
| `brevet_record` | Records a draft and the final a person kept. A difference becomes an override |
| `brevet_chap_ingest` | Imports CHAP review decisions as evidence |
| `brevet_dream` | Runs the dream cycle |
| `brevet_dawn_pending` | Lists the candidates that wait, rules first, with their text |
| `brevet_dawn_decide` | Records a dawn decision on one candidate, on several, or on all waiting eval cases |
| `brevet_release` | Signs and records a release, bound to eval runs or with deltas the approver attests |
| `brevet_rollback` | Returns the agent to an earlier release, as a new signed release |
| `brevet_recall` | Recalls a capability and flags the releases that shipped it |
| `brevet_status` | Shows the version, capabilities by layer, what waits at dawn, rules that another rule covers, signing, the harness, anchors, the CHAP mirror, open recalls, and the state of the chain |
| `brevet_harness` | Shows what the release locked of the harness and which named files changed since |
| `brevet_anchor` | Writes the head of the evidence chain to its anchors |
| `brevet_verify` | Replays the evidence chain and checks it against its anchors and every approval signature |

`brevet_active` serves a rule only when the chain replays and holds its anchored heads, the lock is
the one the release recorded, the release signature and its approvals are valid, `agent.yaml` is the
one released, and the rule's content and conditions are those that were released. When a check on
the release fails, it serves nothing and says why.

Read-only tools carry MCP's read-only hint. The dawn, release, rollback, and recall tools carry the
destructive hint, so a client can ask you before it runs them. Where decisions are signed, these
four return a request and the command that signs it. A call with an argument the tool does not know
is refused.

Sessions record corrections when you ask them to. To have them record without being asked, set
`BREVET_AUTO_CAPTURE=1`, or `runtime_safety.evidence.auto_capture: true` in the manifest.

## Commands

| Command | What it does |
| --- | --- |
| `brevet demo` | Runs the whole loop once on example data, offline |
| `brevet playground` | Steps through the loop in a browser |
| `brevet init` | Writes a starter `agent.yaml` and creates `.brevet/` beside it. `--owner` names whose corrections count |
| `brevet dream` | Mines recurring overrides into candidates and eval cases |
| `brevet dawn` | Lists the candidates that wait, shows one with `--show`, and records decisions with `--decide` and `--notes` |
| `brevet evals` | Lists the recorded eval runs |
| `brevet release` | Passes the gate, then signs and records a release |
| `brevet rollback` | Returns the agent to an earlier release |
| `brevet recall` | Recalls a capability and flags the releases that shipped it |
| `brevet recalls` | Lists the recalls and the agents that have still to confirm them |
| `brevet approver` | Registers approvers, revokes them, lists them, and sets a group's threshold |
| `brevet approve` | Lists the requests that wait for signatures, shows and signs them, or declines them |
| `brevet consent withdraw` | Stops learning from a person and recalls what was built on their overrides |
| `brevet status` | Shows the version, capabilities by layer, what waits, and the state of the chain and the mirror |
| `brevet verify` | Replays the evidence chain and checks its anchors, every approval, and the approvers' keys |
| `brevet anchor` | Writes the head of the evidence chain to its anchors |
| `brevet harness` | Shows which named files changed since the release |
| `brevet benchmark` | Scores the workspace on the four governed-adaptation axes |
| `brevet chap-ingest` | Imports CHAP review decisions as evidence |
| `brevet mirror` | Sends the envelopes that wait for the CHAP mirror and shows how it stands |
| `brevet hook` | Checks a Claude Code tool call against the released tiers |
| `brevet mcp` | Serves the loop to an MCP client |
| `brevet version` | Prints the installed version |

A command works on `./.brevet` unless `--workdir` names another workspace, and uses the manifest
that belongs to it. One that finds something wrong exits with status 1, so a script can rely on it.
`brevet <command> --help` explains the options.

## Settings in agent.yaml

These are the settings that Brevet acts on. The manifest can hold more, such as the model policy or
the loop policy, for you and your framework to read. A release signs all of it. The
[schema](schemas/agent_manifest.schema.json) describes every field.

| Setting | What it does | Without it |
| --- | --- | --- |
| `agent` | Names the agent. Its releases are recorded under this name | required |
| `identity_policy.owner` | The person who answers for the agent, and whose corrections count | nobody is named |
| `identity_policy.mission_group` | The group, or groups, that may promote to Controlled | any mission group |
| `bindings.harness_files` | Files and folders to put under change control | none |
| `bindings.tools` | The four tool tiers | the broker is off |
| `runtime_safety.loop.budgets` | `max_tool_calls` and `max_tool_errors` for each task | no cap |
| `runtime_safety.serve_rules` | How rules reach the agent: `context`, `prompt`, or `none` | worked out from the agent |
| `runtime_safety.harness` | `on_drift`, `env`, and `ignore` | `block`, `record`, and nothing ignored |
| `runtime_safety.evals.repeats` | How often each eval case runs | 1 |
| `runtime_safety.evals.allow_attested` | Accepts attested deltas in production | `false` |
| `runtime_safety.dream` | `enabled`, `eval_cases`, `consent_scope`, and `consented` | on, with eval cases, from every override |
| `runtime_safety.approvals` | `allowed_signers`, `github`, and `github_org` | keys are not checked against a source |
| `runtime_safety.evidence.ledger` | Another file for the evidence chain, or a CHAP workspace to mirror it to | `ledger.jsonl` in the workspace |
| `runtime_safety.evidence.anchors` | Where the head of the chain is anchored | nowhere |
| `runtime_safety.evidence.capture_overrides` | `false` records no corrections | `true` |
| `runtime_safety.evidence.auto_capture` | Has MCP sessions record corrections without being asked | `false` |

A release warns about a top-level setting it does not know. Start the name with `x-` to keep a note
of your own there.

## Working with CHAP

[CHAP](https://github.com/BrightbeamAI/chap) records the work that people and agents share. Brevet
uses it in two directions.

### Learning from CHAP reviews

`brevet chap-ingest <source>` turns the review decisions in a CHAP workspace into evidence. The
source is an audit file or folder, a coordinator's `.db` file, or the URL of a served coordinator
with `--workspace`. An override keeps its diff, rationale, tags, and `intent_preserved`. A rejection
becomes an override that reached another decision, and an approval becomes a draft accepted as it
was.

- Only a person's decisions count. Those of agents and services are counted and left out.
- Each decision is filed under the kind of its own task, whatever order the tasks were finished in.
- The import checks the log's hash chain and says whether it verified, failed, or was never there.
  With `--strict`, it imports nothing unless the chain verified.
- A cursor remembers how far each log was read, so the import can run every day.
- Where a session also recorded the correction itself, name the CHAP task with `chap_task` in
  `brevet_record`, and the two count as one judgement. Without that link, the import skips a record
  that is the same and reports how many look alike.

Reading a coordinator's database leaves it unchanged. A served coordinator that requires signed
reads needs `pip install "brevet[chap]"`.

### Mirroring the evidence chain to CHAP

With `runtime_safety.evidence.ledger: chap:<workspace>`, every envelope is also written to a CHAP
workspace, by a coordinator that runs inside Brevet and keeps its store in `.brevet/chap.db`. That
needs `pip install "brevet[chap]"`. To use a coordinator that is served elsewhere, write
`chap:<workspace>@<url>`, or set `BREVET_CHAP_URL`.

Give the mirror a CHAP workspace of its own. A CHAP desk server admits only the people and the one
agent that its `chap.config.json` names, so the server that takes the mirror has to name
`agent:brevet_runtime` there. Where that workspace requires signatures, Brevet signs with a key of
its own in `.brevet/keys/`.

The local chain is the record of reference. What cannot be delivered waits in the workspace and
goes, in order, with the next envelope or with `brevet mirror`, and `brevet status` shows what is
waiting and why.

## Governing what Claude itself learns

Claude keeps what it learns from you in memory, in saved skills, and in standing instructions.
[examples/claude-cowork](examples/claude-cowork) puts that learning through the governed evolution
loop. Your corrections become overrides, you promote candidates at dawn, and the rules Claude
follows come from a signed release. Name Claude's skill folders, `CLAUDE.md`, and connector settings
under `harness_files`, and a change to any of them shows at the start of the next session until you
release it.

## Where Brevet fits

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/suite-dark.svg">
    <img src="docs/assets/suite-light.svg" alt="CHAP records what happened, Metis captures what experts know, and Brevet governs how the agent changes." width="860">
  </picture>
</p>

| Project | Question it answers | What it owns |
| --- | --- | --- |
| [CHAP](https://github.com/BrightbeamAI/chap) | What happened between people and agents? | The record of tasks, drafts, reviews, and decisions |
| [Metis](https://github.com/BrightbeamAI/metis) | What do our experts know that is not written down? | Experts' know-how, captured as governed memory |
| **Brevet** | How does the agent change, and on whose approval? | Approvals, the state of each capability, and recalls |

Each project owns its records, and Brevet runs without the other two. It writes CHAP-compatible
evidence, learns from CHAP's review decisions, and can mirror its chain to a live CHAP coordinator.
Its capability object extends the tuple that Metis uses for tacit fragments with a `kind`. For a
`memory_fragment` capability, Metis stays the system of record, and Brevet records the binding and
its approval.

## What Brevet stores, and where

Everything is in the workspace, `.brevet/` by default. `brevet.wrap(..., workdir=...)` and
`--workdir` name another folder. Brevet creates it readable only by you, with a `.gitignore` that
keeps it out of version control.

```
.brevet/
├── ledger.jsonl              the evidence chain, one envelope on each line
├── capabilities.jsonl        the capability store; the latest line for an id counts
├── approvals.jsonl           requests and the signatures they have so far
├── keys/                     the signing key, created at the first release
├── releases/<version>.json   what each release shipped: manifest, lock, and file digests
├── objects/                  the content of released harness files, by digest
├── set-aside/                files and edits a rollback moved out of the way
├── agent.yaml                a starter manifest, where none was supplied
├── publishing.json           a release whose files are being written
├── anchor_outbox.jsonl       chain heads that wait for an anchor
├── chap.db                   the store of an embedded CHAP coordinator
├── chap_outbox.jsonl         envelopes that wait for the CHAP mirror
├── chap_refused.jsonl        envelopes that CHAP can never take
├── chap_cursor.json          how far each CHAP source was imported
├── *.torn                    lines that a full disk or a killed process cut off
└── *.lock                    locks that let processes take turns
```

`capabilities.lock` is written beside the manifest. Never commit `.brevet/`, which holds a private
key and the evidence of real work. Approver keys are kept elsewhere, in each person's
`~/.config/brevet/approvers/`.

Several processes can work on one workspace, such as an MCP server, a nightly job, and the command
line. They take turns, and a decision is written to the chain before anything else, so a process
that stops halfway leaves nothing half decided. Use the same version of Brevet in all of them.

## Evidence envelopes

Envelopes are only ever appended. Each is linked to the one before it by
`chain_hash = sha256(canonical(envelope) ‖ prev_hash)`, and names the runtime that wrote it, so
replay applies the rules the envelope was written under.

| Envelope | Written when |
| --- | --- |
| `brevet.task` | the agent is given a task |
| `brevet.artefact` | the agent produces a draft, fails, or has a draft accepted as it was |
| `brevet.override` | an expert's correction is recorded |
| `brevet.candidate` | the dream cycle proposes a candidate rule |
| `brevet.model_assist` | a local model helps to word a candidate |
| `brevet.promotion` | a decision is taken at the dawn gate, whatever its outcome |
| `brevet.eval_run` | the eval cases run |
| `brevet.gate` | the conservative gate blocks a release |
| `brevet.release` | a version is released |
| `brevet.recall` | a capability is recalled |
| `brevet.recall_ack` | an agent or a session confirms that it stopped using a recalled capability |
| `brevet.approver` | an approver is registered or revoked, or a group's threshold changes |
| `brevet.request` | a request that has signatures is closed without being applied |
| `brevet.drift` | the harness differs from its release in a new way |
| `brevet.tool_call` | the broker refuses a call, or allows an `act` or `controlled_act` call |
| `brevet.consent` | a person withdraws consent |

Eval cases enter the store when the dream cycle compiles them, and the chain when someone decides on
them.

## How the repository is organised

```
brevet/
├── brevet/                   the Python package
│   ├── shell.py              brevet.wrap() and the agent object it returns
│   ├── adapters.py           framework adapters and their registry
│   ├── broker.py             the tool broker and the Claude Code hook
│   ├── harness.py            the harness inventory and the drift check
│   ├── _harness_0_4.py       the inventory as 0.4.0 took it, for the locks it wrote
│   ├── serving.py            the rules an agent may follow, checked
│   ├── evidence.py           overrides, worked out from drafts and finals
│   ├── delta.py              the dream cycle
│   ├── assist.py             optional help from a local model
│   ├── lifecycle.py          the capability store, the dawn gate, releases, and recall
│   ├── replay.py             which decisions on the chain count, and who took them
│   ├── releases.py           publishing, the release archive, and rollback
│   ├── recalls.py            recall acknowledgements
│   ├── evals.py              eval cases, the gate, and the binding of runs to releases
│   ├── runner.py             runs the eval cases
│   ├── approvals.py          approver keys, requests, and identity checks
│   ├── identity.py           which identities may decide
│   ├── consent.py            consent scope and withdrawal
│   ├── ledger.py             the evidence chain
│   ├── anchor.py             anchors outside the workspace
│   ├── canonical.py          hashing and Ed25519 signing
│   ├── workspace.py          opening a workspace and finding its manifest
│   ├── workdir.py            folders, permissions, locks, and safe writes
│   ├── models.py             the records as Python objects
│   ├── display.py            decisions as plain text for a person to read
│   ├── chap_client.py        calls to a CHAP coordinator, embedded or served
│   ├── chap_bridge.py        the CHAP mirror
│   ├── chap_log.py           reading a CHAP audit log
│   ├── chap_evidence.py      importing CHAP review decisions
│   ├── benchmark.py          the governed-adaptation profile
│   ├── mcp_server.py         the loop as MCP tools
│   ├── playground.py         the loop in a browser, step by step
│   ├── demo.py               the loop on example data
│   └── cli.py                the brevet command
├── schemas/                  the JSON Schemas of the records
├── examples/
│   ├── pump_vibration.py     the README's example
│   └── claude-cowork/        governing what Claude learns
├── docs/
│   ├── demo.html             the guided tour
│   └── assets/               the figures, in light and dark versions
├── scripts/                  generate the figures, the tour's copies of them, and the PyPI README
├── tests/                    the test suite, which runs offline
└── server.json               the MCP Registry entry
```
