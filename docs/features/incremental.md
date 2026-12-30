# `gulliver incremental`: rebuild only the rows that changed

**The problem.** A model rebuilds the whole table on every run. Most rows did not change. `gulliver incremental`
reads the SQL, says whether it can be incremental, generates the incremental SQL and the dbt config, and measures
how many source rows a run would skip.

```bash
gulliver incremental "select user_id, count(*) as n from events group by 1" --time-column ts --unique-key user_id --period 1d
gulliver incremental -f models/user_ltv.sql --time-column ts --unique-key user_id --period 1d --lookback 1
gulliver incremental "select * from events" --no-savings
```

MCP: `gulliver_incremental` (arguments `sql`, `connection`, `time_column`, `unique_key`, `period`, `lookback`).

## Strategies

| Strategy | When | What it generates |
|---|---|---|
| `append` | no aggregation | read only rows newer than the target's max (merge on `unique_key` for late updates) |
| `partition_overwrite` | grouped by a time grain | dbt `microbatch` config: recompute the recent periods plus `--lookback` |
| `merge_recompute` | grouped (or windowed) by an entity key | recompute only the keys that got new rows, merge on the key |
| `not_safe` | LIMIT, totals over everything, windows without PARTITION BY | keeps the full rebuild and says why (`status: warn`) |

## Options

- `--time-column C`: the column that says which rows are new (for example `ts`). Omit it to let Gulliver guess; the
  result names where the column came from in `time_column_source`.
- `--unique-key K`: one column, or a comma list, that identifies a row. It is needed for merge strategies and can
  be omitted for append-only models.
- `--period P`: how often the model runs or the recompute window, for example `1d` or `1h` (default `1d`).
- `--lookback N`: extra periods to recompute for late data (0 or more, default 1).
- `--no-savings`: do not query the source to measure the saving.

## Example (demo database)

```bash
gulliver demo demo.duckdb --events 100000
export GULLIVER_DSN=demo.duckdb
gulliver incremental "select user_id, count(*) as n from events group by 1" --time-column ts --unique-key user_id --period 1d
```

```text
Strategy: merge_recompute
  note: Add CURRENT_TIMESTAMP AS _gv_loaded_at (or the max source time) to the output so the model knows its last run, or replace the cutoff with your own.

-- incremental SQL
SELECT
  user_id,
  COUNT(*) AS n
FROM (SELECT * FROM events WHERE user_id IN (SELECT DISTINCT user_id FROM events WHERE ts > :last_loaded_at)) AS events
GROUP BY
  1

-- dbt model
{{
  config(
    materialized='incremental',
    incremental_strategy='merge',
    unique_key='user_id'
  )
}}
...
savings: Each run would read about 100,000 of 100,000 source rows (0.0% fewer).
```

The output also has the dbt model text, with `{% if is_incremental() %}` and the cutoff taken from
`MAX(_gv_loaded_at)`.

## Savings and limits

With a connection it measures the saving with one budget-checked count query. On billed engines it compares dry-run
bytes too, and says when you need to partition or cluster the source to turn fewer rows into less money. `--no-savings`
skips that query. It never writes data and does not edit your files. SQLite and ClickHouse models return a clear
error or warning instead of generated SQL. Prove the incremental result against the full model with `gulliver diff`.
