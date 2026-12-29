"""How tables fit together, and what the agent probably meant.

Two things agents get wrong when they write SQL for a database they do not know:

  joins     `add_joins` gives an inspected table its declared keys, and join candidates by column name for the many
            databases that declare none. A candidate is a guess and says so (`basis: "name"`).
  names     `suggest` turns "column usr_id does not exist" into the names that do exist, with the columns of the
            tables involved, so the agent can fix the SQL without another round trip.

Catalog metadata only: no table data is read.
"""

from __future__ import annotations

import difflib
import re
from typing import Any

from sqlglot import exp

from .engines.base import Engine, EngineError, TableInfo

MAX_JOINS = 12
MAX_COLUMNS_SHOWN = 60
CATALOG_TABLES = 500
_KEY = re.compile(r"^(?P<stem>.+?)_?(?:id|key|fk|sk|uuid|code)$", re.I)
_LAYER = re.compile(r"^(?:dim|fct|fact|stg|int|raw|src|base|mart|tbl|t)_", re.I)


def _short(name: str) -> str:
    return re.sub(r'[`"\[\]]', "", name).split(".")[-1].lower()


def _forms(table: str) -> set[str]:
    """`dim_categories` -> dim_categories, categories, category: the words a key column may use for this table."""
    out = {_short(table)}
    out |= {_LAYER.sub("", n) for n in out}
    for n in list(out):
        if n.endswith("ies"):
            out.add(n[:-3] + "y")
        if n.endswith(("ses", "xes", "ches", "shes")):
            out.add(n[:-2])
        if n.endswith("s") and not n.endswith("ss"):
            out.add(n[:-1])
    return out


def likely_joins(table: str, columns: list[str], catalog: dict[str, list[str]],
                 known: set[str] | None = None) -> list[dict[str, str]]:
    """Join candidates by name: events.user_id -> users.user_id, orders.customer_id -> customers.id."""
    out: list[dict[str, str]] = []
    here = _short(table)
    for column in columns:
        low = column.lower()
        match = _KEY.match(low)
        if match is None or low in (known or set()):
            continue
        stem = match.group("stem")
        if stem in _forms(table):      # users.user_id is this table's own key
            continue
        for other, other_columns in catalog.items():
            if _short(other) == here or stem not in _forms(other):
                continue
            names = {c.lower(): c for c in other_columns}
            target = names.get(low) or names.get("id") or names.get("key")
            if target:
                out.append({"column": column, "to": f"{other}.{target}", "basis": "name"})
        if len(out) >= MAX_JOINS:
            break
    return out[:MAX_JOINS]


def add_joins(engine: Engine, info: TableInfo, table: dict[str, Any]) -> None:
    """Add `likely_joins` to an inspect result. Best effort: a catalog that cannot be read adds nothing."""
    try:
        catalog = engine.column_catalog(CATALOG_TABLES)
    except EngineError:
        return
    if not catalog:
        return
    declared = {str(c).lower() for fk in info.foreign_keys for c in fk["columns"]}
    found = likely_joins(info.name, [str(c["name"]) for c in info.columns or []], catalog, declared)
    if found:
        table["likely_joins"] = found


def _close(word: str, names: list[str]) -> list[str]:
    by_low = {n.lower(): n for n in names}
    hits = difflib.get_close_matches(word.lower(), list(by_low), n=3, cutoff=0.6)
    hits += [n for n in by_low if len(word) > 3 and word.lower() in n and n not in hits]
    return [by_low[h] for h in hits[:3]]


def suggest(engine: Engine, tree: exp.Expression | None, refs: list[str], infos: dict[str, TableInfo],
            error: str) -> dict[str, Any]:
    """`did_you_mean` and the columns of the tables involved, for SQL the engine refused over a name."""
    out: dict[str, Any] = {}
    hints: list[dict[str, Any]] = []
    missing = [r for r in refs if r.lower() not in infos]
    if missing:
        try:
            names = [t.name for t in engine.list_tables(limit=200)]
        except EngineError:
            names = []
        for ref in missing:
            found = _close(_short(ref), names) or _close(_short(ref), [_short(n) for n in names])
            if found:
                hints.append({"unknown": ref, "use": found})
        if names and not hints:
            out["tables_that_exist"] = names[:25]
    owners: dict[str, list[str]] = {}
    for ref, info in infos.items():
        for col in info.columns or []:
            owners.setdefault(str(col["name"]).lower(), []).append(f"{ref}.{col['name']}")
    low_error = error.lower()
    unknown: list[str] = []
    if tree is not None and owners and not missing:
        aliases = {a.alias.lower() for a in tree.find_all(exp.Alias)}
        for column in tree.find_all(exp.Column):
            name = column.name.lower()
            if name and name not in owners and name not in aliases and name not in unknown:
                unknown.append(name)
        if not any(name in low_error for name in unknown):      # the engine refused it for another reason
            unknown = []
        elif tree.find(exp.CTE, exp.Subquery):                  # names a CTE makes up are not in the catalog
            unknown = [name for name in unknown if name in low_error]
    for name in unknown:
        found = [full for match in _close(name, list(owners)) for full in owners[match.lower()]]
        hints.append({"unknown": name, "use": found[:4]} if found else {"unknown": name})
    if unknown:
        out["columns"] = {ref: [str(c["name"]) for c in (info.columns or [])[:MAX_COLUMNS_SHOWN]]
                          for ref, info in infos.items() if info.columns}
    if hints:
        out["did_you_mean"] = hints
    return out
