"""Keys and join candidates in `inspect`, and names that do exist when the engine refuses the SQL."""

import duckdb
import pytest

from gulliver import core
from gulliver.config import load_settings
from gulliver.relations import likely_joins


@pytest.fixture
def shop(tmp_path, state):
    path = tmp_path / "shop.duckdb"
    con = duckdb.connect(str(path))
    con.execute("""create table customers(id integer primary key, name varchar);
        create table orders(id integer primary key, customer_id integer references customers(id), amount double);
        create table dim_categories(category_id integer, label varchar);
        create table lines(order_id integer, category_id integer, qty integer, status_code varchar);
        insert into customers values (1, 'a'); insert into orders values (1, 1, 2.0)""")
    con.close()
    return load_settings(dsn=str(path))


def test_inspect_shows_declared_keys(shop):
    orders = core.inspect(shop, table="orders")["table"]
    assert orders["primary_key"] == ["id"]
    assert orders["foreign_keys"] == [{"columns": ["customer_id"], "references": "customers(id)"}]
    assert "likely_joins" not in orders      # the declared key is not repeated as a guess
    assert core.inspect(shop, table="customers")["table"]["referenced_by"] == ["orders(customer_id)"]


def test_inspect_guesses_joins_by_name_and_says_so(shop):
    joins = core.inspect(shop, table="lines")["table"]["likely_joins"]
    assert {"column": "order_id", "to": "orders.id", "basis": "name"} in joins
    assert {"column": "category_id", "to": "dim_categories.category_id", "basis": "name"} in joins
    assert len(joins) == 2      # status_code has no table


def test_the_listing_stays_small(shop):
    for table in core.inspect(shop)["tables"]:
        assert not {"primary_key", "foreign_keys", "referenced_by", "likely_joins", "columns"} & set(table)


def test_own_key_is_not_a_join():
    assert likely_joins("users", ["user_id", "id"], {"users": ["user_id"], "events": ["user_id"]}) == []


def test_wrong_column_names_come_with_the_right_ones(shop):
    out = core.preflight(shop, "select custmer_id, sum(amout) as total from orders group by 1")
    assert out["status"] == "error"
    assert out["did_you_mean"] == [{"unknown": "custmer_id", "use": ["orders.customer_id"]},
                                   {"unknown": "amout", "use": ["orders.amount"]}]
    assert out["columns"] == {"orders": ["id", "customer_id", "amount"]}
    assert "did_you_mean" in out["next_step"]


def test_wrong_table_name(shop):
    out = core.preflight(shop, "select id from custmers limit 1")
    assert out["did_you_mean"] == [{"unknown": "custmers", "use": ["customers"]}]


def test_no_guess_when_nothing_is_close(shop):
    out = core.preflight(shop, "select 1 from zzzz")
    assert out["status"] == "error" and "did_you_mean" not in out
    assert set(out["tables_that_exist"]) == {"customers", "orders", "dim_categories", "lines"}


def test_another_error_gets_no_name_hints(shop):
    out = core.preflight(shop, "select id + name from customers where name = 1.5::date")
    assert out["status"] == "error" and "did_you_mean" not in out and "columns" not in out
