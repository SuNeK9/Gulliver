# `gulliver receipt`: the proof of what an agent ran and what it cost

**The problem.** An agent says it ran a query. You want to know what it ran, what it cost, whether it was inside
the budget, who approved it and what the prediction was against the real numbers. `gulliver receipt` is the
record of that call. Receipts also exist for `preflight`, `rehearse`, `diff` and `check`.

```bash
gulliver receipt latest
gulliver receipt gv-20261230-025504-che-2d718fdd4f21ae43
gulliver receipt --list --limit 3
gulliver receipt --list --status needs_approval --action run
gulliver receipt latest --format json -o receipt.json
```

MCP: `gulliver_receipt` (arguments `receipt_id` or `latest`, `format` = `markdown` or `json`).

`--list` shows recent receipts oldest to newest with id, time, action, status, connection and the start of the SQL.
It takes `--limit` (default 20), `--status` (for example `needs_approval`), `--action` (for example `run` or
`rehearse`) and `--connection`. An empty filtered list names the filters; JSON keeps `receipts: []`.

## What is in a receipt

- The action and status (`ok`, `warn`, `block`, `needs_approval`, ...) and the connection.
- The SQL, with a fingerprint.
- For a preflight or rehearsal: the estimate (bytes, rows, money and how exact it is) and for a rehearsal the
  rungs, the prediction for 100% and its confidence and range.
- For a run: what was really read and returned, including predicted vs actual when a rehearsal exists.
- For a check or diff: the rows that differ, the checks that ran, and sample values behind the result guard.
- Any human approval, with the note.

## Budgets and approval

Limits come from `gulliver.toml`: per query, per day, per session, per agent, bytes and runtime. Over a limit the
query gets `block` and nothing runs. Money above `approval_over_usd` needs a person: the call returns
`needs_approval` and the receipt waits. The human runs:

```bash
gulliver approve <receipt_id> --note "checked with finance"
```

`gulliver approve` is a CLI command for a human and is not an MCP tool. With `[approval] channel = "elicitation"`
the MCP client can show the person a form instead; it is off by default.

## Tamper evidence

Receipts, the spend ledger and approvals are JSON files in `./.gulliver/`, hash-chained. `gulliver audit verify`
checks the chains and prints the entries, the head hash and any problems:

```json
{
  "status": "ok",
  "problems": [],
  "ledger": { "entries": 10, "chained": 10, "head": "5e4fef00..." },
  "receipts": { "entries": 3, "files_checked": 3, "head": "fc136545...", "unaudited": [] },
  "keyed": false
}
```

Save a head hash somewhere else and later pass `gulliver audit verify --head HASH` to prove that nothing up to it
changed. Without `GULLIVER_AUDIT_KEY` the chain shows edits, but anyone who can write the folder can rebuild it;
the tool says so in `notes`.

## Limits

- It reads the local `./.gulliver/` log only. It runs no SQL.
- An unknown id returns an error; use `latest` for the newest receipt.
- `gulliver prune --older-than 30d --keep-last N` removes old receipts and expired approvals (`--dry-run` shows what
  it would remove).
- `-o PATH` writes the receipt in `--format` as well as printing it.
