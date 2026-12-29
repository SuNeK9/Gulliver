# SQLite

```bash
gulliver --dsn app.db inspect                 # any file that is a SQLite database
gulliver --dsn sqlite:///data/app.db status   # relative path; four slashes for an absolute one
```

```toml
[connections.app]
engine = "sqlite"
path = "/abs/path/app.db"
```

Nothing to install: it uses the `sqlite3` module that comes with Python.

## What is safe about it

- The file is opened with `mode=ro` and `query_only`, so SQLite itself refuses to write.
- SQLite's authorizer refuses every action that is not a read while a statement is compiled: `ATTACH`, `PRAGMA`,
  `VACUUM INTO`, `load_extension` and writes fail even when the parser misses something.
- `SELECT "nosuch" FROM t` is an error. Plain SQLite reads a double-quoted name that does not exist as a piece of text
  and returns `nosuch` for every row, which looks like an answer.
- Binary values are shown as `<binary, N bytes>`.

## Estimates and rehearsals

- `EXPLAIN QUERY PLAN` says which tables are read in full, which through an index and how they nest; Gulliver
  multiplies that by the row counts. Files up to 200 MB are counted exactly. Above that the last `ANALYZE` or the
  highest rowid is used, and `notes` says so. The label is always `heuristic`.
- A sample is a hash of the row number, so a seed takes the same rows again. Views and `WITHOUT ROWID` tables have no
  row number: there every rehearsal draws new rows. SQLite still reads the whole table for a sample, so a rehearsal
  saves work after the scan, not the scan itself.

## Not available on SQLite

`gulliver_fix` rewrites (none has been proven for SQLite's date and type rules), `gulliver_explain` findings,
`gulliver_incremental` and `gulliver_health`.
