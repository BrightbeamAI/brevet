# Security policy

## Reporting a vulnerability

Please report a suspected vulnerability privately to **oss@brightbeam.com**. Do not open a public
issue for it. You will have an acknowledgement within five working days.

These reports are of particular interest, given what Brevet protects:

- a way to raise a capability's authority without a recorded human or mission-group identity
  ([SPEC.md](SPEC.md) section 2, invariant I2)
- a decision, a release, or a change to the approver register that counts without the signatures the
  workspace requires, a change to a mission group without that group's quorum among them
- a signature that can be used for something other than what the approver was shown, for a second
  decision, or in another workspace
- Evidence-layer material that reaches a lock (invariant I1), or recalled material that reaches a
  lock or a running agent (section 7)
- a change to the evidence chain that `brevet verify` does not find, one made behind its anchors
  included
- an agent on the trial or production channel that runs anything other than its latest signed
  release, such as a changed manifest, lock, or harness that still verifies
- a tool call that gets past the tiers a release declares

## Supported versions

| Version | Supported |
| --- | --- |
| 0.5.x | yes |
| 0.4.x and earlier | no, upgrade to 0.5 |

Security fixes ship as a patch release of the supported version. [CHANGELOG.md](CHANGELOG.md) lists
them under "Security".

## What Brevet assumes

[SPEC.md](SPEC.md) states the rules a deployment enforces, and [ABOUT.md](ABOUT.md) shows how to
switch on each control, under "Signed approvals" and "Running in production".

- Without registered approvers, Brevet records the identity a decision is given and cannot check it.
  Anyone who can write to the workspace can then decide in any name. Register approvers where that
  matters.
- An attacker who controls the workspace does not hold an approver's unlocked key. Keys live outside
  the workspace, encrypted with a passphrase or held as the approver's own SSH key, and can be
  checked against an allowed-signers file or GitHub.
- An attacker who controls the workspace cannot write to every anchor. Without an anchor, a chain
  that was cut short at the end, or replaced as a whole, still verifies.
- The program that calls `brevet.wrap()` is trusted. The tool broker checks the calls that go
  through the agent's framework. Code that calls a function directly, or a tool that starts a
  program of its own, is outside its reach.
