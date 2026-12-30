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
# Budgets and receipts

Did the query run? What did it cost? Which limit stopped it? Gulliver saves a receipt for each
preflight, rehearsal and run. You can read it without running the SQL again.

## Why did a free query stop?

DuckDB costs $0, but a scan can still be too big. In an empty folder, save this as `gulliver.toml`.

```toml
[budget]
max_bytes = 1024
```

Run these commands in that folder. The output is shortened. Your receipt ID will differ.

```console
$ gulliver demo demo.duckdb --events 100000
    "events": 100000,

$ gulliver --dsn demo.duckdb run "SELECT sum(amount) FROM events"
# Gulliver receipt `gv-20261230-030421-run-703ccf6426dc082d`

**run** on `default` (duckdb) - **BLOCKED**

$ gulliver receipt latest
## Gate

- Blocked: estimated scan 781.2 KB is over the limit 1.0 KB
```

Gulliver blocked the query before it ran (exit 2). The receipt shows the SQL, connection, estimate,
decision and next step. A completed run adds time, rows, bytes and cost where known. It also shows
any approval and compares rehearsal predictions with actual results.

Replace `latest` with an ID to read a specific receipt. Markdown is the default. Use `--format json`
for scripts or `-o PATH` to save a copy. `--list` shows the last 20 receipts. Change that with `--limit`
or filter by `--status`, `--action` and `--connection`.

## Which limits apply?

Set limits under `[budget]` in `gulliver.toml`. The table shows the defaults.

| Status | What happened | What to do |
|---|---|---|
| `block` | The query would exceed `max_query_usd` ($1), `day_usd` ($10), `max_bytes` (500 GiB) or `max_runtime_s` (900 seconds predicted). | Scan less data or wait for the budget to reset. Approval cannot lift these limits. |
| `needs_rehearsal` | The estimate exceeds `rehearse_over_usd` ($0.10) or, for free or unpriced scans, `rehearse_over_bytes` (10 GiB). | Rehearse the same SQL first. |
| `needs_approval` | The cost exceeds `approval_over_usd` ($0.25). [Fast spending or repeated runs](runaway.md) can also trigger this. | Give the human the receipt ID and wait. |

`session_usd` and `agent_day_usd` add optional hard limits. `max_output_rows` caps the preview
at 200 rows by default. It does not limit the scan.

For `needs_approval`, a human checks the SQL and price, then runs `gulliver approve <receipt_id>` in the
same folder. With simulated billing, the reply included this line.

```text
  "next_step": "The agent may now call gulliver_run with the same SQL (valid for 24 hours)."
```

Retry on the same connection. If the cost rises above the approved amount, ask again.

## What the agent sees over MCP

`gulliver_run` returns `status`, `next_step` and `receipt_id`. Pass that ID to `gulliver_receipt` for
Markdown. With `format` set to `json`, read `receipt.status` for the original decision. In the example,
the lookup returns `ok` and the run says `block`. The agent has no approval tool. A human can also
enable an [approval form in the MCP client](mcp-native.md).

## Has the receipt changed?

```console
$ gulliver audit verify
  "status": "ok",
  "problems": [],
```

Gulliver checks two hash chains in `.gulliver/`. One records spending. The other records the hash of
each receipt and approval. Each entry links to the previous one. Gulliver recomputes the hashes and
checks the files. An edit or an unexpected deletion gives `fail` (exit 4).

Anyone who can write the folder can rebuild an unkeyed chain. Set `GULLIVER_AUDIT_KEY` where the agent
cannot read it. Even a keyed chain can lose its last entries. For each nonempty chain, save its last
hash (`ledger.head` or `receipts.head`) outside the folder. Later, use `--head` once per saved hash
to check that the chain still includes it.
