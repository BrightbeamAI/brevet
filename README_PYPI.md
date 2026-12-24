<!-- Generated from README.md by scripts/make_pypi_readme.py for PyPI. Edit README.md, then run the script. -->
<p align="center">
  <img src="https://raw.githubusercontent.com/BrightbeamAI/brevet/v0.5.0/docs/assets/brevet-banner.svg" alt="Brevet by Brightbeam Applied Research. Govern how your agents evolve. Change control for what AI agents learn." width="100%">
</p>

<p align="center">
  <a href="https://brightbeam.works/brevet/"><b>Website</b></a> ·
  <a href="https://github.com/BrightbeamAI/brevet/blob/v0.5.0/ABOUT.md"><b>Documentation</b></a> ·
  <a href="https://brightbeam.works/brevet/resources/brevet-change-control-preprint.pdf"><b>Paper</b></a> ·
  <a href="https://pypi.org/project/brevet/"><b>PyPI</b></a> ·
  <a href="https://github.com/BrightbeamAI/chap"><b>CHAP</b></a>
</p>

<p align="center">
  <a href="https://pypi.org/project/brevet/"><img src="https://img.shields.io/pypi/v/brevet?color=EA4700" alt="PyPI version"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.10%2B-1f6feb" alt="Python 3.10+"></a>
  <a href="https://github.com/BrightbeamAI/brevet/blob/v0.5.0/LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-2ea043" alt="License: Apache-2.0"></a>
  <a href="https://github.com/BrightbeamAI/chap"><img src="https://img.shields.io/badge/CHAP-compatible-282829" alt="CHAP-compatible"></a>
</p>

<!-- mcp-name: io.github.BrightbeamAI/brevet -->

Brevet is a local-first Python runtime that puts what an AI agent learns under change control. It
wraps the agent you already have. The corrections people make to the agent's work become proposed
rules, a named person approves each one, approved rules ship in signed releases, and any rule can be
recalled.

## What an agent learns, and who approved it

AI agents change how they work while they are in use. They save memories, write themselves new
skills, and edit their own instructions. When a person changes how work is done, an organisation
writes the change down, has someone approve it, and keeps the version that came before. An agent's
changes to itself pass through none of these steps, so three questions about it go unanswered.

| Question | How Brevet answers it |
| --- | --- |
| What has the agent learned? | Each release has a `capabilities.lock`. It lists every capability the agent learned, with the hash of its content, and the harness the release runs with: prompts, skills, tools, settings, and libraries. |
| Who approved it? | The record names the person or the review board that promoted each capability, and the corrections it came from. Where the workspace requires signatures, each decision carries them. |
| How do we take it back? | A recall withdraws the capability from running agents and flags every release that shipped it. A rollback returns the agent to an earlier release. |

## The governed evolution loop

<p align="center">
    <img src="https://raw.githubusercontent.com/BrightbeamAI/brevet/v0.5.0/docs/assets/how-it-works-light.svg" alt="The governed evolution loop. The agent works under one signed harness. An expert's correction is recorded as an override. The dream cycle turns recurring overrides into candidate capabilities with no authority. At the dawn gate a named human or mission group promotes, holds or rejects each candidate. Evals replay the overrides, and the conservative gate must pass before a trial or production release. Promoted capabilities ship in a signed release listed in capabilities.lock. A capability that proves wrong is recalled, and every release that shipped it is flagged." width="900">
</p>

The agent works by day under one release, and learning happens apart from the work. Every step goes
on a hash-linked record that anyone holding it can check.

| Term | What it is |
| --- | --- |
| Override | A person's correction of the agent's draft, with the reason |
| Dream | An offline cycle that finds overrides that keep recurring and proposes a candidate for each group of them |
| Candidate | A proposed capability, such as a rule or a skill. It has no authority until someone promotes it |
| Dawn | The gate where a named person or a mission group promotes, holds, or rejects each candidate, or sends it back |
| Mission group | The named review board that answers for the agent's work |
| Evals | The overrides, replayed as tests of what the next release would ship |
| Release | A signed version of the agent. On the trial and production channels, the agent runs only its latest one |
| Recall | The withdrawal of a capability that proved wrong |
| Evidence chain | The append-only record of every step, which `brevet verify` checks |

[GLOSSARY.md](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/GLOSSARY.md) defines every term.

## One rule, from correction to recall

A quality reviewer at a pharmaceutical plant checks how an agent rates equipment problems. The agent
rates pump vibration during cleaning as *minor*. She changes it to *major* each time, because that
vibration is an early sign of seal wear. After four overrides, the dream cycle proposes a rule. Her
mission group promotes it at dawn, and release 0.2.0 ships with it. Months later, engineers trace
the vibration to a faulty sensor. The mission group recalls the rule, and Brevet flags release
0.2.0.

<p align="center">
    <img src="https://raw.githubusercontent.com/BrightbeamAI/brevet/v0.5.0/docs/assets/example-light.svg" alt="The example as a timeline. Over three weeks the reviewer records four overrides. That night the dream cycle proposes a candidate rule at the Evidence layer. Next morning at dawn the mission group promotes it, and release 0.2.0 ships signed. Months later the rule is recalled and release 0.2.0 is flagged." width="860">
</p>

<details>
<summary>The same story in Python</summary>

```python
import brevet


def triage_agent(task, context):
    """Stands in for your agent. It follows the rules that Brevet gives it."""
    rules = " ".join(rule["content"] for rule in context["brevet"]["rules"])
    return "severity: major" if "seal wear" in rules else "severity: minor"


agent = brevet.wrap(triage_agent)

# Work and override: the reviewer corrects the drafts and says why.
for pump in ("P-301", "P-302", "P-305", "P-309"):
    result = agent.run(f"Pump {pump}: vibration high during cleaning",
                       task_family="equipment_triage")
    agent.record_final(result.task_id, "severity: major",
                       participant="human:qa.reviewer@example.com",
                       rationale="Vibration during cleaning is an early sign of seal wear.",
                       tags=["vibration-during-cleaning"])

# Dream: corrections that keep recurring become a candidate rule, and test cases.
agent.dream()
candidates = agent.dawn()
rule = next(c for c in candidates if c.kind == "prompt_rule")

# Dawn: the mission group reads the candidates and promotes them.
for candidate in candidates:
    agent.dawn(decide=(candidate.capability_id, "promote"),
               approver="mission_group:quality_team")

# Evals: the corrections replay as tests, without the rule and with it.
before = agent.evaluate(baseline=True)
after = agent.evaluate()

# Release: signed, and bound to those two runs.
agent.release(to_version="0.2.0", channel="trial",
              approver="mission_group:quality_team", evals=(before, after))

# Recall: the rule proves wrong. The record is then checked from start to end.
agent.recall(rule.capability_id, reason="The vibration came from a faulty sensor.",
             issued_by="mission_group:quality_team")
print(agent.verify())
```

[examples/pump_vibration.py](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/examples/pump_vibration.py) tells the story in full, and
[ABOUT.md](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/ABOUT.md#the-worked-example) shows what it prints.

</details>

## Quickstart

```console
pip install brevet
brevet demo                  # the whole loop, on example data
brevet playground            # the loop step by step, in your browser
```

Both run on your machine, with no model and no network connection. To see the loop as a guided tour,
clone the repository and open `docs/demo.html` in a browser.

## Connect Brevet to your agent

`brevet.wrap(agent)` recognises agents built with LangGraph, the Claude Agent SDK, DeepAgents,
AutoGen, LlamaIndex, Pydantic AI, the Google Agent Development Kit, CrewAI, and the OpenAI Agents
SDK. It also takes any Python function. Your framework keeps running the agent.

| Area | Brevet provides | You supply |
| --- | --- | --- |
| The agent | Its approved rules with each task, a check on every tool call, and a check that nothing changed since the release | The agent and its framework |
| Corrections | The override, worked out from the draft and the final | The version a person kept, and their reason |
| Decisions | The dawn queue, signed approvals, and a register of approvers | The people who decide, and the source that vouches for their keys |
| Releases | Evals, the conservative gate, the signed manifest and lock, an archive, and rollback | A scorer, where the built-in one does not fit your task |
| Records | The evidence chain on your own disk, and copies of its head elsewhere | A place outside the workspace for those copies, backups, and access control |

`uvx brevet mcp` offers the loop to MCP clients such as Claude Desktop, Claude Code, and Cursor
([setup](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/ABOUT.md#the-mcp-server)). [examples/claude-cowork](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/examples/claude-cowork) uses it to
govern what Claude itself learns.

## Controls for production

- [Signed approvals](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/ABOUT.md#signed-approvals) prove who took each decision. An agent can ask for a
  promotion or a release, and only a person's key can grant it.
- [Releases are bound to eval runs](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/ABOUT.md#releases-bound-to-their-evals), and a
  [rollback](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/ABOUT.md#rollback) is a signed release of its own.
- [Recalls](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/ABOUT.md#recalls-confirmed-where-agents-run) reach an agent with its next task, and the
  agent's confirmation goes on the record.
- The [tool broker](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/ABOUT.md#the-tool-broker) checks each tool call against the tiers the release
  grants. Tools that act stay off on the shadow channel.
- [Anchors](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/ABOUT.md#an-anchored-evidence-chain) keep the head of the evidence chain outside the
  workspace, so a record that was cut short or replaced is found out.

## Read this next

| Read | For |
| --- | --- |
| [ABOUT.md](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/ABOUT.md) | How each stage works, how to connect an agent, the controls, the MCP server, the commands, and the settings |
| [examples/claude-cowork](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/examples/claude-cowork) | Governing what Claude learns from you, with a setup script |
| [GLOSSARY.md](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/GLOSSARY.md) | Every term, with its plain meaning first |
| [SPEC.md](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/SPEC.md) | The rules any implementation must follow |
| [BENCHMARK.md](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/BENCHMARK.md) | How to measure governed adaptation. `brevet benchmark` scores a workspace |
| [SECURITY.md](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/SECURITY.md) | What Brevet protects against, and how to report a vulnerability |
| [CHANGELOG.md](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/CHANGELOG.md) | What changed in each release, and what to do when you upgrade |
| [CONTRIBUTING.md](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/CONTRIBUTING.md) | How to contribute |
| [CHAP](https://github.com/BrightbeamAI/chap) and [Metis](https://github.com/BrightbeamAI/metis) | The protocol that records work people and agents share, and the memory that holds what experts know. [ABOUT.md](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/ABOUT.md#where-brevet-fits) says how the three work together |

Brevet is in alpha. Before 1.0 a minor release may change how something works, and its changelog
says what to do.

## Citation

If you use Brevet in research, please cite it as [CITATION.cff](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/CITATION.cff) describes. The paper
is *Brevet: Change Control for What Self-Evolving AI Agents Learn* (Shahid, Suttie and Black, 2026).

## Licence

Apache-2.0. See [LICENSE](https://github.com/BrightbeamAI/brevet/blob/v0.5.0/LICENSE). Brevet is a [Brightbeam](https://github.com/BrightbeamAI)
project.
