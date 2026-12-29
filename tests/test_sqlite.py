"""SQLite: the query loop, the read-only wall in SQLite itself, estimates, samples and the tools around it."""

from __future__ import annotations

import sqlite3

import pytest

from gulliver import core, features, indexadvisor
from gulliver.config import Connection, connection_from_dsn, load_settings
from gulliver.engines import EngineError, get_engine
from gulliver.engines.sqlite_engine import SQLiteEngine, _strict_names

ORDERS = 200_000


@pytest.fixture(scope="module")
def path(tmp_path_factory):
    file = tmp_path_factory.mktemp("sqlite") / "shop app.db"
    con = sqlite3.connect(file)
    con.executescript(f"""
        CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, email TEXT, country TEXT);
        CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers, total REAL,
                             status TEXT, created_at TEXT, payload BLOB);
        CREATE TABLE tags (order_id INTEGER, tag TEXT, PRIMARY KEY (order_id, tag),
                           FOREIGN KEY (order_id) REFERENCES orders (id)) WITHOUT ROWID;
        CREATE TABLE "odd name" ("a b" TEXT, "select" INTEGER);
        INSERT INTO "odd name" VALUES ('x', 1), (NULL, 2);
        WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 5000)
          INSERT INTO customers SELECT i, 'c' || i, 'c' || i || '@example.com', substr('NLBEDEFR', 1 + 2 * (i % 4), 2) FROM n;
        WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < {ORDERS})
          INSERT INTO orders SELECT i, 1 + (i * 7919) % 5000, (i % 1000) / 10.0, CASE WHEN i % 10 THEN 'paid' END,
            date('2026-01-01', '+' || (i % 300) || ' days'), x'00ff' FROM n;
        INSERT INTO tags SELECT id, 'new' FROM orders WHERE id <= 1000;
        CREATE INDEX orders_customer ON orders (customer_id);
        CREATE VIEW paid AS SELECT * FROM orders WHERE status = 'paid';
    """)
    con.close()
    return str(file)


@pytest.fixture
def shop(path, state):
    return load_settings(dsn=path)


@pytest.fixture
def engine(shop):
    with get_engine(shop.connection()) as eng:
        yield eng


# -- connecting ----------------------------------------------------------------------------------------------------
def test_dsn_forms(path, tmp_path, monkeypatch):
    assert connection_from_dsn(path).engine == "sqlite"           # by its first bytes, whatever it is called
    assert connection_from_dsn("new.sqlite").engine == "sqlite"
    assert connection_from_dsn("new.db").engine == "duckdb"
    assert connection_from_dsn("sqlite:///data/app.db").params["path"] == "data/app.db"
    posix = path.replace("\\", "/")
    for dsn in ("sqlite:///" + posix, "sqlite:///" + posix.lstrip("/")):
        SQLiteEngine(connection_from_dsn(dsn)).close()


def test_missing_and_foreign_files(tmp_path):
    with pytest.raises(EngineError, match="not found"):
        SQLiteEngine(Connection("x", "sqlite", {"path": str(tmp_path / "no.db")}))
    (tmp_path / "text.db").write_text("hello, this is not a database at all" * 50)
    with pytest.raises(EngineError, match="Could not open"):
        SQLiteEngine(Connection("x", "sqlite", {"path": str(tmp_path / "text.db")}))
    assert not (tmp_path / "no.db").exists()


# -- metadata ------------------------------------------------------------------------------------------------------
def test_inspect(shop):
    tables = {t["name"]: t for t in core.inspect(shop)["tables"]}
    assert tables["orders"]["rows"] == ORDERS and tables["orders"]["bytes"] > 5 * ORDERS
    assert tables["paid"]["kind"] == "view" and "odd name" in tables
    orders = core.inspect(shop, table="orders")["table"]
    assert orders["primary_key"] == ["id"] and orders["referenced_by"] == ["tags(order_id)"]
    assert orders["foreign_keys"] == [{"columns": ["customer_id"], "references": "customers(id)"}]
    assert core.inspect(shop, table='"odd name"')["table"]["rows"] == 2
    assert core.inspect(shop, table="nope")["status"] == "error"


def test_did_you_mean(shop):
    res = core.preflight(shop, "select totl from orders")
    assert res["status"] == "error" and "total" in str(res["did_you_mean"])


# -- the loop ------------------------------------------------------------------------------------------------------
def test_preflight_rehearse_run(shop):
    sql = ("select c.country, count(*) as n, sum(o.total) as total from orders o join customers c "
           "on c.id = o.customer_id group by c.country")
    pre = core.preflight(shop, sql)
    assert pre["status"] == "ok" and pre["estimate"]["bytes"] > 0 and pre["estimate"]["accuracy"] == "heuristic"
    reh = core.rehearse(shop, sql)
    assert reh["status"] in ("ok", "warn") and len(reh["rungs"]) == 3 and reh["method"] == "bernoulli"
    run = core.run(shop, sql)
    assert run["status"] == "ok" and sum(r["n"] for r in run["preview"]) == ORDERS


@pytest.mark.parametrize("sql,truth", [
    ("select id from orders where total < 20", ORDERS // 5),
    ("select o.id from orders o join customers c on c.id = o.customer_id where c.country = 'NL'", ORDERS // 4),
    ("select customer_id, count(*) from orders group by customer_id", 5000),
])
def test_predicted_rows_hold_the_truth(shop, sql, truth):
    pred = core.rehearse(shop, sql)["prediction"]["output_rows"]
    assert pred["low"] <= truth <= pred["high"], pred


def test_samples_repeat_and_are_independent(engine):
    def ids(seed, fraction):
        clause = engine.sample_clause_for("orders", fraction, seed, "bernoulli")
        return {r["id"] for r in engine.execute(f"SELECT id FROM orders {clause}", 10**6).preview}

    a, b = ids(42, 0.1), ids(43, 0.1)
    assert a == ids(42, 0.1) and ids(42, 0.01) < a
    assert abs(len(a) - ORDERS / 10) < 800 and abs(len(b) - ORDERS / 10) < 800
    assert abs(len(a & b) - ORDERS / 100) < 300
    assert abs(len([i for i in a if i % 10 == 0]) - ORDERS / 100) < 300       # not in step with the row number
    for ref in ("tags", "paid"):      # no row number there
        assert "random()" in engine.sample_clause_for(ref, 0.1, 42, "bernoulli")


def test_estimate_follows_the_plan(engine):
    full = engine.estimate("select sum(total) from orders").bytes
    assert engine.estimate("select * from orders where id = 5").bytes < full / 1000
    assert engine.estimate("select * from orders where customer_id = 5").bytes < full / 1000
    crossed = engine.estimate("select count(*) from orders a cross join orders b where a.total > b.total")
    assert crossed.bytes > 1000 * full and any("once for each row" in n for n in crossed.notes)


# -- nothing but reading -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("sql", [
    "ATTACH DATABASE 'other.db' AS other", "PRAGMA writable_schema = 1", "SELECT load_extension('x')",
    "DELETE FROM orders", "CREATE TABLE t (a)", "SELECT * FROM pragma_database_list", "VACUUM INTO 'copy.db'",
    "INSERT INTO customers (name) VALUES ('x')", "DROP TABLE orders", "CREATE TEMP TABLE t (a)", "BEGIN IMMEDIATE",
])
def test_sqlite_itself_refuses(engine, sql, tmp_path):
    with pytest.raises(EngineError):
        engine.execute(sql, 5)
    assert engine.execute("select count(*) as n from orders", 1).preview == [{"n": ORDERS}]


def test_the_gate_refuses_first(shop):
    for sql in ("delete from orders", "attach 'x.db' as y", "select load_extension('evil')", "pragma user_version"):
        assert core.run(shop, sql)["status"] == "block", sql


def test_a_mistyped_quoted_name_is_an_error_not_text(shop, engine):
    with pytest.raises(EngineError, match="no such column"):
        engine.execute('select "nosuch" from customers', 1)
    assert core.preflight(shop, 'select "nosuch" from customers')["status"] == "error"
    assert engine.execute('select "a b", \'say "hi"\' as s from "odd name" -- "x"', 1).preview == [{"a b": "x", "s": 'say "hi"'}]
    assert _strict_names('select "a""b`c" from [x"y]') == 'select `a"b``c` from [x"y]'


def test_writes_need_a_human_and_stay_in_the_file(tmp_path, state):
    file = tmp_path / "w.db"
    con = sqlite3.connect(file)
    con.executescript("create table t (a); insert into t values (1), (2)")
    con.close()
    sql = "create table copy as select * from t"
    assert core.run(load_settings(dsn=str(file)), sql, allow_write=True)["status"] == "block"
    (tmp_path / "gulliver.toml").write_text(f"[connections.w]\nengine = 'sqlite'\npath = '{file}'\nallow_write = true\n")
    settings = load_settings(config_path=tmp_path / "gulliver.toml")
    assert core.run(settings, sql, allow_write=True)["status"] == "ok"
    con = sqlite3.connect(file)
    assert con.execute("select count(*) from copy").fetchone() == (2,)
    con.close()
    with get_engine(settings.connection(), read_only=False) as eng, pytest.raises(EngineError):
        eng.execute("ATTACH DATABASE 'x.db' AS x", 1)


def test_time_limit_and_odd_values(engine):
    with pytest.raises(EngineError, match="runtime limit"):
        engine.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT count(*) FROM n", 1, 0.2)
    row = engine.execute("select payload, 9e999 as inf, cast(x'ff41' as text) as t from orders limit 1", 1).preview[0]
    assert row == {"payload": "<binary, 2 bytes>", "inf": "inf", "t": "\ufffdA"}


# -- the tools around it -------------------------------------------------------------------------------------------
def test_checks_profile_diff_and_verify(shop):
    from gulliver import answer_check, profile

    res = features.check(shop, "orders", unique=["id"], not_null=["status"], accepted=["status=paid"],
                         ranges=["total=0:100"], relationships=["customer_id=customers.id"])
    failed = {c["check"] for c in res["checks"] if not c["passed"]}
    assert res["status"] == "fail" and failed == {"not_null"}, res
    prof = profile.profile(shop, "orders", columns=["total", "status"])
    cols = {c["name"]: c for c in prof["columns"]}
    assert prof["rows"] == ORDERS and cols["status"]["null_pct"] == 10.0
    assert sum(b["count"] for b in cols["total"]["histogram"]) == ORDERS
    same = features.diff(shop, "orders", "select * from orders", key=["id"])
    assert same["identical"] is True
    changed = features.diff(shop, "customers", "select id, name, email, case when id = 7 then 'XX' else country end "
                            "as country from customers", key=["id"])
    assert changed["identical"] is False and changed["differences"]["changed"]["count"] == 1
    fan = answer_check.verify_answer(shop, "select sum(o.total) as total from orders o join tags t on t.order_id = o.id "
                                     "join customers c on c.id = o.customer_id")
    assert fan["status"] in ("ok", "warn", "fail") and fan["checks"]


def test_a_diff_with_duckdb_agrees(shop, path, tmp_path):
    import duckdb

    con = duckdb.connect(str(tmp_path / "copy.duckdb"))
    con.execute("create table customers (id bigint, name varchar, email varchar, country varchar)")
    con.executemany("insert into customers values (?, ?, ?, ?)",
                    sqlite3.connect(path).execute("select * from customers where id <= 500").fetchall())
    con.close()
    (tmp_path / "gulliver.toml").write_text(f"[connections.a]\nengine = 'sqlite'\npath = '{path}'\n"
                                            f"[connections.b]\npath = '{tmp_path / 'copy.duckdb'}'\nengine = 'duckdb'\n")
    settings = load_settings(config_path=tmp_path / "gulliver.toml")
    res = features.diff(settings, "select * from customers where id <= 500", "customers", key=["id"], connection="a",
                        right_connection="b")
    assert res["identical"] is True, res


def test_what_does_not_apply_says_so(shop):
    res = features.incremental(shop, "select * from orders")
    assert res["status"] == "error" and "SQLite" in res["error"]


def test_existing_indexes_are_known(engine):
    assert ["customer_id"] in engine.indexes()["orders"]
    assert indexadvisor.existing_indexes(engine, ["orders"])["orders"] == [["customer_id"]]


def test_loop_guard_sees_new_data(tmp_path, state):
    file = tmp_path / "v.db"
    con = sqlite3.connect(file, isolation_level=None)
    con.execute("create table t (a)")
    with get_engine(connection_from_dsn(str(file))) as eng:
        before = eng.data_version(["t"])
        assert before and before == eng.data_version(["t"])
        con.execute("insert into t select 1")
        assert eng.data_version(["t"]) != before
        assert eng.data_version(["nope"]) is None
    con.close()


def test_json_each_works_and_the_schema_table_stays_closed(shop):
    """Older SQLite versions report the first use of a table-valued function as an UPDATE of sqlite_master."""
    assert core.run(shop, "select value from json_each('[1,2,3]')")["preview"][-1]["value"] == 3
    with SQLiteEngine(shop.connection()) as engine:
        engine.table_info("orders")
        for sql in ("update sqlite_master set sql = ''", "select * from pragma_table_list"):
            with pytest.raises(sqlite3.Error):
                engine.con.execute(sql)
