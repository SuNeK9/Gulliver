"""SQLite: application databases in one local file, through Python's own sqlite3. Free to run.

The file is opened read-only, and SQLite's authorizer refuses everything that is not a read while a statement is
compiled: ATTACH, PRAGMA, writes and functions that touch files never run, whatever the parser thought of the SQL.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import quote as url_quote

import sqlglot
from sqlglot import exp

from .. import cancel
from ..config import Connection
from ..identifiers import parse_table_ref
from .base import HEURISTIC, Engine, EngineError, Estimate, ExecResult, TableInfo

EXACT_COUNT_FILE = 200_000_000     # up to this file size every table is counted; above it the row count is estimated
WIDTH_ROWS = 200
_PRIME = 2_147_483_647             # products of two numbers below it fit in SQLite's 64-bit integers

# Action codes of sqlite3_set_authorizer (sqlite.org/c3ref/c_alter_table.html); Python 3.10 does not name them all.
_INSERT, _PRAGMA, _READ, _SELECT, _UPDATE, _CREATE_TABLE, _FUNCTION, _RECURSIVE = 18, 19, 20, 21, 23, 2, 31, 33
_PRAGMAS = {"table_xinfo", "table_list", "foreign_key_list", "index_list", "index_info", "index_xinfo"}
_REFUSED = {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer", "fsdir", "sqlite_drop_column",
            "sqlite_rename_column", "sqlite_rename_table"}


class SQLiteEngine(Engine):
    name = "sqlite"
    dialect = "sqlite"
    billed = False
    text_type = "TEXT"

    def __init__(self, connection: Connection, read_only: bool = True):
        super().__init__(connection, read_only)
        self.path = str(self.params.get("path") or "")
        if not self.path or not os.path.isfile(self.path):
            raise EngineError(f"SQLite file not found: {self.path or '(no path given)'}")
        full = os.path.abspath(self.path).replace(os.sep, "/")
        uri = "file:" + url_quote(full if full.startswith("/") else "/" + full) + ("?mode=ro" if read_only else "?mode=rw")
        try:
            self.con = sqlite3.connect(uri, uri=True, check_same_thread=False, isolation_level=None)
            self.con.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except sqlite3.Error as exc:
            raise EngineError(f"Could not open SQLite database {self.path}: {exc}") from exc
        self.con.text_factory = lambda raw: raw.decode("utf-8", "replace")
        self._add_functions()
        if read_only:
            self.con.execute("PRAGMA query_only = 1")
        for name in ("json_each", "json_tree"):   # see _authorize: in 3.40 and older the first use counts as a write
            try:
                self.con.execute(f"SELECT 1 FROM {name}('[]')").fetchone()
            except sqlite3.Error:                 # built without JSON
                pass
        self._own = threading.local()     # set while Gulliver reads the schema itself
        self.con.set_authorizer(self._authorize)
        self._cache: dict[str, TableInfo] = {}

    def _add_functions(self) -> None:
        """Functions that Gulliver's own SQL uses on every engine and that some SQLite builds lack."""
        def numeric(fn):
            return lambda *args: None if any(a is None for a in args) else fn(*args)

        missing = {"mod": (2, numeric(lambda a, b: math.fmod(a, b) if isinstance(a, float) else a % b if b else None)),
                   "floor": (1, numeric(math.floor)), "least": (-1, numeric(min)), "greatest": (-1, numeric(max)),
                   "gv_md5_int": (1, lambda raw: None if raw is None else int(
                       hashlib.md5(raw, usedforsecurity=False).hexdigest()[:7], 16))}
        for name, (count, fn) in missing.items():
            try:
                self.con.execute(f"SELECT {name}({', '.join(['1'] * (2 if count < 0 else count))})").fetchone()
            except sqlite3.Error:
                self.con.create_function(name, count, fn, deterministic=True)

    def _authorize(self, action: int, first: str | None, second: str | None, _db: str | None, _via: str | None) -> int:
        if action in (_SELECT, _READ, _RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == _FUNCTION:
            return sqlite3.SQLITE_DENY if str(second).lower() in _REFUSED else sqlite3.SQLITE_OK
        own = getattr(self._own, "on", False)
        if action == _PRAGMA:
            return sqlite3.SQLITE_OK if own and str(first).lower() in _PRAGMAS else sqlite3.SQLITE_DENY
        if action == _UPDATE and own and str(first).lower() == "sqlite_master":
            return sqlite3.SQLITE_OK      # older SQLite asks this when it declares a pragma_ table; nothing is written
        if not self.read_only and action in (_INSERT, _UPDATE, _CREATE_TABLE):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    def close(self) -> None:
        try:
            self.con.close()
        except sqlite3.Error:  # pragma: no cover
            pass

    def interrupt(self) -> str:
        self.con.interrupt()
        return "stopped"    # in this process: the running call raises, and nothing else keeps going

    # -- metadata ------------------------------------------------------------------
    def _meta(self, sql: str, params: tuple = ()) -> list[tuple]:
        self._own.on = True
        try:
            return self.con.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            raise EngineError(_clean(exc)) from exc
        finally:
            self._own.on = False

    def _objects(self) -> dict[str, tuple[str, str, str]]:
        """lower-case name -> (name, table or view, its CREATE statement), without SQLite's own tables."""
        rows = self._meta("SELECT name, type, coalesce(sql, '') FROM sqlite_master WHERE type IN ('table', 'view') "
                          "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name")
        try:      # the tables behind a full-text index are not data (SQLite 3.37 and newer can tell)
            shadow = {r[0] for r in self._meta("SELECT name FROM pragma_table_list WHERE type = 'shadow'")}
        except EngineError:
            shadow = set()
        return {str(n).lower(): (str(n), str(t), str(s)) for n, t, s in rows if n not in shadow}

    def _columns(self, table: str) -> list[dict[str, Any]]:
        rows = self._meta("SELECT name, type, pk FROM pragma_table_xinfo(?) WHERE hidden <> 1 ORDER BY cid", (table,))
        return [{"name": n, "type": t or "ANY", "_pk": pk} for n, t, pk in rows]

    def _rows(self, table: str) -> tuple[int | None, str | None]:
        """(row count, a note when it is not exact)."""
        name = self.quote(table)
        if os.path.getsize(self.path) <= EXACT_COUNT_FILE:
            return int(self._meta(f"SELECT count(*) FROM {name}")[0][0]), None
        try:
            stat = self._meta("SELECT stat FROM sqlite_stat1 WHERE tbl = ? AND stat IS NOT NULL LIMIT 1", (table,))
            if stat:
                return int(str(stat[0][0]).split()[0]), "row count from the last ANALYZE"
        except (EngineError, ValueError, IndexError):
            pass
        rowid = self._rowid(table)
        if rowid is None:
            return None, "row count unknown: run ANALYZE once to let SQLite store it"
        top = self._meta(f"SELECT max({rowid}) FROM {name}")[0][0]
        return int(top or 0), "row count is the highest rowid; deleted rows count too"

    def _rowid(self, table: str) -> str | None:
        """A name for the row number of this table, or None (views, WITHOUT ROWID tables, virtual tables)."""
        found = self._objects().get(table.lower())
        if found is None or found[1] != "table" or found[2].upper().startswith("CREATE VIRTUAL"):
            return None
        taken = {c["name"].lower() for c in self._columns(found[0])}
        for name in ("rowid", "_rowid_", "oid"):
            if name not in taken:
                try:
                    self.con.execute(f"SELECT {name} FROM {self.quote(found[0])} LIMIT 0")
                    return name
                except sqlite3.Error:
                    return None
        return None

    def _info(self, name: str) -> TableInfo:
        cached = self._cache.get(name.lower())
        if cached is not None:
            return cached
        rows, note = self._rows(name)
        columns = self._columns(name)
        width = 8.0 * len(columns)
        total = " + ".join(f"coalesce(length(CAST({self.quote(c['name'])} AS BLOB)), 0)" for c in columns)
        try:
            measured = self._meta(f"SELECT avg(gv_w) FROM (SELECT {total} AS gv_w FROM {self.quote(name)} "
                                  f"LIMIT {WIDTH_ROWS})")[0][0]
            width = float(measured) + len(columns) + 2 if measured is not None else width
        except EngineError:       # more columns than one expression may hold
            pass
        info = TableInfo(name=name, rows=rows, bytes=None if rows is None else int(rows * width),
                         columns=[{"name": c["name"], "type": c["type"]} for c in columns])
        info.primary_key = [c["name"] for c in sorted(columns, key=lambda c: c["_pk"]) if c["_pk"]]
        info.notes.append(f"bytes are estimated from the width of the first {WIDTH_ROWS} rows")
        if note:
            info.notes.append(note)
        self._cache[name.lower()] = info
        return info

    def list_tables(self, limit: int = 50) -> list[TableInfo]:
        tables, views = [], []
        for name, kind, _ in self._objects().values():
            if kind == "view":
                views.append(TableInfo(name=name, kind="view", notes=["views have no stored size"]))
            else:
                tables.append(self._info(name))
        tables.sort(key=lambda t: -(t.bytes or 0))
        return (tables + views)[:limit]

    def _find(self, ref: str) -> tuple[str, str, str] | None:
        parsed = parse_table_ref(ref, "sqlite")
        if parsed is None or parsed.is_function:
            return None
        catalog, schema, name = parsed.parts()
        if catalog or (schema and schema.lower() != "main"):
            return None
        return self._objects().get(name.lower())

    def table_info(self, ref: str) -> TableInfo | None:
        found = self._find(ref)
        if found is None:
            return None
        name, kind, _ = found
        if kind == "view":
            columns = [{"name": c["name"], "type": c["type"]} for c in self._columns(name)]
            return TableInfo(name=ref, kind="view", columns=columns, notes=["views have no stored size"])
        base = self._info(name)
        info = TableInfo(name=ref, rows=base.rows, bytes=base.bytes, columns=base.columns, notes=list(base.notes),
                         primary_key=list(base.primary_key))
        for other, other_kind, _ in self._objects().values():
            if other_kind != "table":
                continue
            keys: dict[int, list[tuple]] = {}
            for key, target, source, column in self._meta(
                    'SELECT id, "table", "from", "to" FROM pragma_foreign_key_list(?) ORDER BY id, seq', (other,)):
                keys.setdefault(key, []).append((target, source, column))
            for parts in keys.values():
                columns = [p[1] for p in parts]
                if other == name:
                    to = [p[2] for p in parts if p[2]] or list(self._primary_key(parts[0][0]))
                    info.foreign_keys.append({"columns": columns, "references": f"{parts[0][0]}({', '.join(to)})"})
                if str(parts[0][0]).lower() == name.lower():
                    info.referenced_by.append(f"{other}({', '.join(columns)})")
        return info

    def _primary_key(self, table: str) -> list[str]:
        return [c["name"] for c in sorted(self._columns(table), key=lambda c: c["_pk"]) if c["_pk"]]

    def column_catalog(self, limit: int = 500) -> dict[str, list[str]] | None:
        names = [n for n, _, _ in self._objects().values()][:limit]
        return {n: [c["name"] for c in self._columns(n)] for n in names}

    def indexes(self) -> dict[str, list[list[str]]]:
        """Lower-case table name -> the columns of each index (expressions left out)."""
        out: dict[str, list[list[str]]] = {}
        for name, kind, _ in self._objects().values():
            if kind == "table":
                out[name.lower()] = [[r[0] for r in self._meta(
                    "SELECT name FROM pragma_index_info(?) WHERE name IS NOT NULL ORDER BY seqno", (index,))]
                    for (index,) in self._meta("SELECT name FROM pragma_index_list(?)", (name,))]
        return out

    def view_sources(self, ref: str) -> list[str] | None:
        """The tables a view reads (from its definition), or None when ref is not a view."""
        found = self._find(ref)
        if found is None or found[1] != "view":
            return None
        from ..sqlsafety import classify

        try:
            body = sqlglot.parse_one(found[2], read="sqlite").expression
        except sqlglot.errors.SqlglotError:
            return None
        return None if body is None else list(classify(body.sql(dialect="sqlite"), "sqlite").tables)

    def data_version(self, tables: list[str]) -> str | None:
        """Time and size of the database file and its write-ahead log, and SQLite's own change counter (bytes 24 to 27
        of the file): every commit changes one of them."""
        found = [self._find(t) for t in tables]
        if not found or any(f is None or f[1] != "table" for f in found):
            return None
        stamps = []
        for path in (self.path, self.path + "-wal"):
            try:
                st = os.stat(path)
                stamps.append(f"{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                stamps.append("none")
        try:
            with open(self.path, "rb") as fh:
                stamps.append(fh.read(28)[24:].hex())
        except OSError:
            return None
        return f"sqlite:{os.path.realpath(self.path)}:" + "|".join(stamps)

    # -- estimation ----------------------------------------------------------------
    def estimate(self, sql: str) -> Estimate:
        """EXPLAIN QUERY PLAN says which tables are read in full, which through an index, and how they nest; the row
        counts say how much that is. How many rows come out is not in there: rehearse to learn that."""
        try:
            plan = self.con.execute(f"EXPLAIN QUERY PLAN {_strict_names(sql)}").fetchall()
        except (sqlite3.Error, sqlite3.Warning) as exc:
            raise EngineError(_clean(exc)) from exc
        total, notes = self._plan_bytes(plan, _aliases(sql))
        return Estimate(bytes=int(min(total, 2**62)), rows=None, cost_usd=0.0, accuracy=HEURISTIC,
                        source="sqlite EXPLAIN QUERY PLAN and row counts", notes=notes +
                        ["SQLite runs locally: no money is charged; time is the budget."])

    def _plan_bytes(self, plan: list[tuple], aliases: dict[str, str]) -> tuple[float, list[str]]:
        children: dict[int, list[tuple[int, str]]] = {}
        for node, parent, _, detail in plan:
            children.setdefault(int(parent), []).append((int(node), str(detail)))
        notes: list[str] = []

        def walk(parent: int, times: float) -> float:
            read, loop = 0.0, times      # siblings are nested loops, the first one outermost
            for node, detail in children.get(parent, []):
                match = _STEP.match(detail)
                info = self._step_table(match, aliases) if match else None
                if info is not None and match is not None:
                    rows, size = float(info.rows or 0), float(info.bytes or 0)
                    how = match.group("how") or ""
                    if match.group("op") == "SCAN":
                        read += loop * size
                        if loop > times and loop * rows > 1e7:
                            notes.append(f"reads all of {info.name} once for each row before it in the join: an index on "
                                         "the join column avoids that")
                        loop *= max(1.0, rows)
                    elif "AUTOMATIC" in how:
                        read += size         # SQLite builds the missing index first
                    else:
                        found = 1.0 if "PRIMARY KEY (rowid=" in how else min(rows, 10.0) if "=?" in how else rows / 4
                        read += loop * found * (size / rows if rows else 0.0)
                        loop *= max(1.0, found)
                read += walk(node, loop if detail.startswith("CORRELATED") else times)
            return read

        return walk(0, 1.0), notes

    def _step_table(self, match: re.Match[str], aliases: dict[str, str]) -> TableInfo | None:
        for name in (match.group("alias"), match.group("table")):
            if name:
                found = self._objects().get(aliases.get(name.lower(), name).lower())
                if found is not None and found[1] == "table":
                    return self._info(found[0])
        return None

    # -- execution -----------------------------------------------------------------
    def execute(self, sql: str, preview_rows: int, timeout_s: float | None = None,
                max_bytes_billed: int | None = None) -> ExecResult:
        timed_out = threading.Event()
        timer = None
        if timeout_s:
            def _stop() -> None:
                timed_out.set()
                self.con.interrupt()

            timer = threading.Timer(timeout_s, _stop)
            timer.daemon = True
            timer.start()
        start = time.perf_counter()
        try:
            if cancel.cancelled():   # the client gave up before this query started
                raise EngineError(cancel.MESSAGE)
            cursor = self.con.execute(_strict_names(sql))
            columns = [d[0] for d in (cursor.description or [])]
            preview: list[dict[str, Any]] = []
            total = 0
            while batch := cursor.fetchmany(10_000):
                for row in batch[: max(0, preview_rows - len(preview))]:
                    preview.append({c: _jsonable(v) for c, v in zip(columns, row, strict=False)})
                total += len(batch)
        except (sqlite3.Error, sqlite3.Warning) as exc:
            if timed_out.is_set():
                raise EngineError(f"Stopped after {timeout_s:.0f}s (runtime limit).") from exc
            if cancel.cancelled():
                raise EngineError(cancel.MESSAGE) from exc
            raise EngineError(_clean(exc)) from exc
        finally:
            if timer:
                timer.cancel()
        if not self.read_only:
            self._cache.clear()
        return ExecResult(columns=columns, preview=preview, rows=total, elapsed_s=time.perf_counter() - start,
                          bytes_processed=None, cost_usd=0.0, truncated=total > len(preview))

    # -- portable SQL --------------------------------------------------------------
    def text(self, expr: str) -> str:
        return f"COALESCE(CASE typeof({expr}) WHEN 'blob' THEN hex({expr}) ELSE CAST({expr} AS TEXT) END, '<gv-null>')"

    def md5_int(self, text_expr: str) -> str:
        return f"gv_md5_int(CAST({text_expr} AS BLOB))"     # as bytes: text in a SQLite file need not be valid UTF-8

    def query_column_types(self, sql: str) -> dict[str, str] | None:
        """Declared types of the columns that come straight from a table; SQLite has no type for the others."""
        try:
            tree = sqlglot.parse_one(sql, read="sqlite")
        except sqlglot.errors.SqlglotError:
            return None
        tables = [t.name for t in tree.find_all(exp.Table)]
        if len(tables) != 1 or (found := self._objects().get(tables[0].lower())) is None:
            return None
        declared = {c["name"].lower(): str(c["type"]) for c in self._columns(found[0])}
        try:
            return {c.lower(): declared[c.lower()] for c in self.query_columns(sql) if c.lower() in declared}
        except EngineError:
            return None

    def supported_methods(self) -> tuple[str, ...]:
        return ("bernoulli",)

    def sample_clause(self, fraction: float, seed: int, method: str) -> str:
        """Without a row number (views, WITHOUT ROWID): every row on its own, not repeatable."""
        return f"WHERE abs(random() % {_PRIME}) < {round(fraction * _PRIME)}"

    def sample_clause_for(self, ref: str, fraction: float, seed: int, method: str) -> str:
        """A hash of the row number, so the same seed takes the same rows. SQLite has no XOR: two rounds of
        multiply, square and modulo a prime mix enough that samples with different seeds are independent."""
        found = self._find(ref)
        rowid = self._rowid(found[0]) if found else None
        if rowid is None:
            return self.sample_clause(fraction, seed, method)
        mixed = int(hashlib.sha256(f"gulliver:{seed}".encode()).hexdigest(), 16)
        a, b, c = (mixed % (_PRIME - 1) + 1, (mixed >> 64) % _PRIME, (mixed >> 128) % (_PRIME - 1) + 1)
        one = f"((abs({rowid} % {_PRIME}) * {a} + {b}) % {_PRIME})"
        two = f"(({one} * {one} % {_PRIME}) * {c} + {one}) % {_PRIME}"
        return f"WHERE {two} < {round(fraction * _PRIME)}"


_STEP = re.compile(r"^(?P<op>SCAN|SEARCH)(?: TABLE)? (?P<table>.+?)(?: AS (?P<alias>.+?))?"
                   r"(?: USING (?P<how>.*?))?(?: LEFT-JOIN)?$")


def _aliases(sql: str) -> dict[str, str]:
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except sqlglot.errors.SqlglotError:
        return {}
    out: dict[str, str] = {}
    for table in tree.find_all(exp.Table):
        out.setdefault(table.alias_or_name.lower(), table.name)
    return out


_TOKENS = re.compile(r"""'(?:[^']|'')*'|--[^\n]*|/\*.*?(?:\*/|$)|`(?:[^`]|``)*`|\[[^\]]*\]|"((?:[^"]|"")*)\"""", re.S)


def _strict_names(sql: str) -> str:
    """SQLite reads "nosuch" as the text 'nosuch' when no such column exists, so a typing error returns a wrong answer
    instead of an error. `nosuch` in backquotes is always a name: write every double-quoted name that way."""
    def name(match: re.Match[str]) -> str:
        if match.group(1) is None:
            return match.group(0)
        return "`" + match.group(1).replace('""', '"').replace("`", "``") + "`"

    return _TOKENS.sub(name, sql)


def _clean(exc: Exception) -> str:
    text = str(exc).strip()
    if text in ("not authorized", "authorization denied") or text.startswith("not authorized to use"):
        return f"SQLite refused this: {text}. Gulliver only allows reading tables here."
    return text.splitlines()[0] if text else type(exc).__name__


def _jsonable(value: Any) -> Any:
    if isinstance(value, bytes):
        return f"<binary, {len(value)} bytes>"
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value
