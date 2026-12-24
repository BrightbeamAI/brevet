# CHAP reviews on their way to Brevet

A CHAP coordinator that you reach only through MCP tools has no file to open. The weekly digest
therefore copies its audit log here: it appends what `chap_audit_read` returns to
`audit-<workspace>.jsonl`, one entry on each line as it came, and `brevet_chap_ingest` reads this
folder. If you can reach the coordinator's database file or its URL, point `brevet_chap_ingest` at
that and leave this folder out.

These files only carry the log across. The evidence of record is the chain in
`../.brevet/ledger.jsonl`. An import can be repeated at any time, since a cursor remembers how far
each log was read and a review that is on the evidence chain is not written twice.
