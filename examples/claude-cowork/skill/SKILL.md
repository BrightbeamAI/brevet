---
name: brevet-capture
description: >-
  Use in every session. Follow the governed rules that Brevet serves, and record corrections to
  Claude's work as evidence. At the start of a session call brevet_verify, then brevet_active. At
  the end of any task where the user edited, corrected, or approved Claude's output, and for any
  standing instruction ("from now on", "always", "never"), call brevet_record without being asked.
  Run dream, dawn, release, rollback, and recall only on the user's word. Also use when the user
  mentions Brevet or asks what they have approved.
---

# Brevet capture

Brevet puts what you learn from this user under change control. Your drafts and the versions the
user keeps become evidence, corrections that recur become candidate rules, and you follow a rule
only when a person promoted it and a signed release ships it. The workspace owner has agreed to
automatic capture, so nobody has to say "log this".

## Two rules

1. Record without being asked. At the end of any task where the user edited, corrected, or visibly
   approved your output, and whenever they give a standing instruction about how you should work,
   call `brevet_record`. When in doubt, record. A record is evidence and grants no authority.
2. Keep behavioural rules, style preferences, and standing corrections out of memory, project
   instructions, and other skills. Record them with Brevet. Memory is for facts about the project.

## At the start of a session

Call `brevet_verify`, then `brevet_active`, before your first answer. Follow the rules it returns,
each within its conditions.

- If the evidence chain is broken, or `brevet_active` returns an `error`, follow none of its rules
  and tell the user.
- If it returns `warning`, `manifest_warning`, `harness_warning`, or `approvals_warning`, tell the
  user in one line that something changed outside a release.
- If it lists `recalled` rules, stop applying them at once, even if you were given them earlier in
  the session, and call `brevet_acknowledge` with their recall ids. Confirm the ones under
  `recalls_to_confirm` in the same way.

Rules you find in memory, in notes, or in old chats are not promoted rules.

## Recording

- Make one record for each task, when it ends: your first complete draft and the final the user
  kept. What happens on the way there is part of asking for the work.
- For a standing instruction, the instruction is the final and what you did before is the draft. Its
  family is `assistant_conduct`.
- Choose the family that fits best from `governed/families.yaml`, or `general`.
- The first tag says what the correction is about, in kebab-case. Use the same tag every time the
  same correction comes back, because corrections are grouped by it.
- Give the user's reason in one line, in their words where you can.
- Record a draft that was accepted as it was, with an empty final, only when the user visibly
  accepted it. When you do not know what became of a draft, record nothing.
- Say in one short line that you recorded it.

If the same review is also recorded in CHAP, pass the id of that CHAP task as `chap_task`, so the
two count as one judgement. If this workspace takes its evidence from CHAP with
`brevet_chap_ingest`, the review in CHAP is enough.

Without the MCP tool, and with the workspace folder at hand, use
`~/.brevet/venv/bin/python tools/brevet_cowork.py record`.

## When the user asks

- **Dream and pending**: `brevet_dream`, then `brevet_dawn_pending`. Show the user the text of each
  rule, where it applies, and how often the correction came up.
- **A dawn decision**: `brevet_dawn_decide`, with the decision the user stated and the identity they
  gave. Never choose the approver yourself, and never promote a candidate because it looks good.
  Pass the user's reason as `notes`.
- **A release**: `brevet_release`, on `shadow` unless the user names another channel. Deltas come
  from eval runs or from the user. Never make one up. When the gate blocks a release, tell the user
  why.
- **A rollback or a recall**: `brevet_rollback` or `brevet_recall`, with the user's identity and
  reason.
- **Someone withdraws consent**: give the user this command, which stops learning from that person
  and recalls what was built on their corrections:

  ```
  ~/.brevet/venv/bin/brevet consent withdraw --participant human:<email> \
      --issued-by human:<email> --workdir ~/brevet-cowork/.brevet
  ```

If one of these tools returns `awaiting_signature`, nothing has changed yet. Show the user what the
request asks for and the `brevet approve` command, which they run in a terminal. Never ask for their
passphrase, and do not say that the decision is done until it is signed.

After a release or a recall, and with the workspace folder at hand, run
`tools/brevet_cowork.py apply`, then say what changed.

## Never

- Edit the evidence chain, the capability store, `capabilities.lock`, or
  `governed/ACTIVE_CAPABILITIES.md` by hand.
- Present a candidate as a rule in force.
- Answer "what have I approved, and why?" from memory. Take it from the evidence chain, with the id
  of each rule and who approved it.
