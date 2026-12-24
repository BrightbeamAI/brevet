# The weekly dawn digest

A scheduled task that runs the dream cycle once a week and shows you what waits for a decision. In
Claude, say "create a scheduled task called brevet-dawn-digest that runs on Fridays at 9am with this
prompt", and paste the prompt below. Replace two placeholders first:

- `<WORKSPACE>` is your Brevet workspace, `~/brevet-cowork` by default.
- `<CHAP_WORKSPACE>` is your CHAP workspace. If you do not use CHAP, delete step 2.

Click **Run now** once after you create it. What you allow during that run is stored with the task,
so later runs do not stop to ask.

---

You are running the weekly Brevet digest. Brevet is change control for what this Claude learns, and
its tools (`brevet_*`) work on the workspace at `<WORKSPACE>`. CHAP tools (`chap_*`) may be there as
well, with the reviews in the workspace `<CHAP_WORKSPACE>`.

Do these steps in order.

1. Call `brevet_verify`. If `chain_ok` is false, report only that, and that it has to be looked into
   before anything else. Stop there.

2. Bring new CHAP reviews in as evidence. If anything in this step fails, note it in one line and go
   on.
   a. Take the `seq` of the last line of
      `<WORKSPACE>/chap-sink/audit-<CHAP_WORKSPACE>.jsonl`. If the file is missing or empty, take -1.
   b. Call `chap_audit_read` for `<CHAP_WORKSPACE>` with `range.from_seq` set to that number plus 1.
      If it returns no entries, note "no new CHAP reviews" and go to step 3.
   c. Append each entry to that file as one line of JSON, exactly as it was returned, with every
      field. Create the file if it is missing. Never change or reorder the lines that are there.
   d. Call `brevet_chap_ingest` with `source` set to the `chap-sink` folder. Report `chain`,
      `overrides`, `approvals`, `rejections`, and `duplicates_skipped`. Skipped duplicates are
      reviews that a session had recorded already.

3. Call `brevet_dream`, then `brevet_anchor`. If no anchor is configured, say nothing about it.

4. Call `brevet_dawn_pending` and `brevet_status`.

5. Write the digest, in 18 lines at most: the state of the chain, what came from CHAP, the open
   recalls (`recalls_open`), and each rule that waits, with its id, its title, and how often the
   correction came up. Give the number of waiting eval cases in one line. If nothing waits, say so
   in one sentence. If `covered_rules` is there, name those rules.

6. End with how to decide, for example: "promote cap_xxx as human:you@example.com" or
   "reject cap_xxx".

Do not promote, hold, reject, release, or recall anything yourself. Those need the owner's
instruction and identity.
