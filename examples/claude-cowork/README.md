# Governing what Claude learns

Claude keeps what it learns from you in memory, in saved skills, and in project instructions. Nobody
approves it, it has no version, and there is no sure way to take a lesson back. This example puts
that learning through Brevet, with you as the approver. The agent is one you already use, and the
corrections you make in ordinary conversation are all it needs.

| Stage | What happens here |
| --- | --- |
| Work | Claude drafts in your chats, as before |
| Override | You change a draft and use your own version. Claude records its first draft, your final, your reason in a line, and a tag |
| Dream | When you ask, corrections that recur become candidate rules. They have no authority |
| Dawn | You read the candidates in the chat, and promote, hold, or reject each one under your name |
| Release | Promoted rules go into a signed release. Every new session fetches them with `brevet_active`, which checks the record and the release first |
| Recall | You recall a rule that proved wrong. Claude stops applying it, says so on the record, and later releases leave it out |

## Set it up

You need the Claude desktop app, Python 3.10 or later, and macOS or Linux.

```console
git clone https://github.com/BrightbeamAI/brevet && cd brevet
bash examples/claude-cowork/setup.sh --owner you@example.com
```

| Option | What it sets | Default |
| --- | --- | --- |
| `--owner` | Your email, which every correction and decision is recorded under | from `git config` |
| `--workspace` | The folder that holds your records | `~/brevet-cowork` |
| `--mission-group` | The group name you can also decide as | `review_board` |
| `--chap-workspace` | Your CHAP workspace, if you record reviews there ([below](#if-your-reviews-are-in-chap)) | none |
| `--claude-config` | Claude's configuration file, on Linux for example | where the macOS app keeps it |

The script installs Brevet in `~/.brevet/venv`, creates the workspace, and adds the Brevet server to
Claude's configuration, with a backup of the file beside it. It also turns on automatic capture,
which is your consent for sessions to record corrections without being asked. You can switch it off
with `runtime_safety.evidence.auto_capture` in the workspace's `agent.yaml`. Running the script
again is safe.

Then:

1. Quit Claude completely and open it again.
2. Open [skill/SKILL.md](skill/SKILL.md) in a Claude chat and say "save this as a skill named
   brevet-capture". It tells Claude when to record and what to do with the rules.
3. In a new conversation, say "call brevet_status". You should see your agent at version 0.1.0, with
   an intact evidence chain.
4. If you like, schedule the weekly digest, as [digest/dawn-digest.md](digest/dawn-digest.md)
   describes.

`governed/families.yaml` in the workspace names the kinds of work you want governed. Corrections are
grouped by them, so add your own. `assistant_conduct`, for standing rules about how Claude works,
and `general`, for everything else, should stay.

### What Claude may do without asking

The script writes `.claude/settings.json` in the workspace. It allows the Brevet tools that read, or
that add evidence. Claude asks you before it takes a dawn decision, releases, rolls back, or
recalls. For sessions in another project, copy
[settings/claude-settings.json](settings/claude-settings.json) to that project's
`.claude/settings.json`. On Team and Enterprise plans, an organisation setting may have to allow
"Always allow" for connector tools first.

## A week with it

On Monday you ask for the weekly summary. Claude drafts it, and you move the escalations to the top
before you send it. Claude records one override, tagged `escalations-first`, with your reason. The
same happens on Wednesday and on Friday.

On Saturday you say "run the Brevet dream and show me what is pending". One candidate rule appears,
with your three reasons in it. You say "promote it as human:you@example.com", then "release 0.2.0".
From the next session on, Claude's summaries start with the escalations.

If the rule stops being right, you say "recall it". Sessions stop applying it from then on.

"What have I approved, and why?" is answered from the evidence chain, with the id of each rule, who
approved it, and the reasons behind it.

### Which channel to release on

Brevet cannot run Claude to test it, so there are no eval runs here, and the setup switches eval
cases off. Release on `shadow`, the default, which needs no numbers. Sessions receive the rules of a
shadow release too. The channel matters for the [tool tiers](#tool-tiers-in-claude-code) in Claude
Code. A trial release needs both deltas, attested by you.

## If your reviews are in CHAP

A judgement should be recorded in one place. If your review decisions already go to a
[CHAP](https://github.com/BrightbeamAI/chap) workspace, `brevet_chap_ingest` turns them into
evidence, and sessions need not record them again. Only a person's decisions count. An override
keeps its diff, rationale, tags, and `intent_preserved`, a rejection counts as another decision, and
an approval as a draft accepted as it was.

Where a session records a correction in both, pass the id of the CHAP task to `brevet_record` as
`chap_task`. The two then count as one judgement, whichever arrives first. Without the id, the
import skips a record that is the same and reports how many look alike.

Point `brevet_chap_ingest` at the coordinator's database file or its URL. If you can reach the
coordinator only through MCP tools, there is no file to open, so the weekly digest copies the log
across: it appends what `chap_audit_read` returns to `chap-sink/` in the workspace and imports that
folder. `setup.sh --chap-workspace <id>` creates the folder.

## Sign your decisions

By default your decisions are recorded under the identity you give, and an assistant that can call
the Brevet tools could give it too. To prove that a decision is yours, register a key in a terminal:

```console
~/.brevet/venv/bin/brevet approver add --identity human:you@example.com \
    --group mission_group:review_board --workdir ~/brevet-cowork/.brevet
```

Then release again and sign that release, because from now on `brevet_active` serves only signed
ones. When you say "promote it" in a chat, Claude prepares a request and gives you a
`brevet approve` command. Nothing changes until you run it in a terminal, read what it asks for, and
enter your passphrase. Claude cannot use the key. After a session with several decisions,
`brevet approve --all --workdir ~/brevet-cowork/.brevet` goes through every request that waits for
you.

## Put Claude's own files under change control

Skills, `CLAUDE.md` files, and connector settings shape Claude as much as learned rules do. Name
them in `agent.yaml`, and each release locks a digest of every file:

```yaml
bindings:
  harness_files:
    - ~/.claude/CLAUDE.md
    - ~/.claude/skills/
    - ~/Library/Application Support/Claude/claude_desktop_config.json
```

The workspace keeps a copy of each file, so that a rollback can bring it back. Leave out files with
secrets that you do not want copied there.

Release straight after you edit `agent.yaml`. Until then `brevet_active` serves no rules, because
the file is no longer the one that was signed. After that, Claude tells you at the start of a
session when one of the files changed, and `brevet_harness` lists them. Release again to accept the
change.

## Keep an anchor elsewhere

An edit to the evidence chain breaks it, and any check finds that. A chain that was cut short at the
end, or replaced as a whole, can only be found out with a copy of its head kept somewhere else. A
synced folder will do. The setting is in your own configuration, outside the workspace:

```console
mkdir -p ~/.config/brevet
echo "file:$HOME/Library/Mobile Documents/com~apple~CloudDocs/brevet-anchors.jsonl" \
    >> ~/.config/brevet/anchors
~/.brevet/venv/bin/brevet anchor --workdir ~/brevet-cowork/.brevet
```

The last command anchors the history the workspace already has. From then on, Brevet anchors after
every decision, release, and recall, and refuses a chain that no longer holds an anchored head.

## Tool tiers in Claude Code

Declare under `bindings.tools` in `agent.yaml` which tools Claude may use, release it, and add
Brevet as a hook in `.claude/settings.json`:

```json
{"hooks": {
  "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command",
    "command": "~/.brevet/venv/bin/brevet hook --workdir ~/brevet-cowork/.brevet"}]}],
  "PostToolUse": [{"matcher": "*", "hooks": [{"type": "command",
    "command": "~/.brevet/venv/bin/brevet hook --workdir ~/brevet-cowork/.brevet"}]}]}}
```

The hook applies the tiers and the channel of the latest release. It refuses a tool that is not
declared, an `act` tool on shadow, and any call it cannot check. In production, Claude Code asks you
before a `controlled_act` call, and the PostToolUse hook records that you granted it.

## Working from the command line

`tools/brevet_cowork.py` in the workspace runs the same steps without the MCP server. `apply` writes
the rules that `brevet_active` would serve to `governed/ACTIVE_CAPABILITIES.md`, and `check` says
whether that file is up to date.

## What is stored, and where

Everything stays on your machine:

- In `~/brevet-cowork/.brevet/`: the evidence chain, the capability store, the workspace's signing
  key, and a copy of what each release shipped. A record holds the task, Claude's draft, your final,
  your reason, and your tags, under the owner's name in `agent.yaml`.
- In `~/brevet-cowork/`: `agent.yaml`, `capabilities.lock`, and the readable copy of the rules.
- In `~/.config/brevet/`: your approver keys and your anchor settings.

Brevet sends nothing anywhere unless you name an anchor or a CHAP coordinator.

## Uninstall

Delete `~/.brevet/venv`, the workspace folder, and `~/.config/brevet`. Remove the `brevet` entry
from `claude_desktop_config.json`, and delete the `brevet-capture` skill in Claude.
