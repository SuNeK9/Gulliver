"""The lean tool set: a short tool list, every other tool through gulliver_more, and answers without echoes."""

import asyncio
import json

import pytest

pytest.importorskip("mcp.server.mcpserver")

from mcp import Client  # noqa: E402

from gulliver import mcp_lean, mcp_server  # noqa: E402
from gulliver.mcp_server import build_server  # noqa: E402

SQL = "select user_id, count(*) as n from events where ts >= '2025-01-01' group by 1"


@pytest.fixture
def server(demo_db, state, monkeypatch):
    monkeypatch.setitem(mcp_server._ARGS, "dsn", demo_db)
    return build_server("lean")


def call(server, name, args):
    async def go():
        async with Client(server) as client:
            return await client.call_tool(name, args)
    return asyncio.run(go())


def listed(server):
    async def go():
        async with Client(server) as client:
            return (await client.list_tools()).tools
    return asyncio.run(go())


def test_the_list_is_short(server):
    tools = listed(server)
    assert [t.name for t in tools] == [*mcp_lean.LEAN, mcp_lean.MORE]
    size = len(json.dumps([t.model_dump(by_alias=True, exclude_none=True) for t in tools], separators=(",", ":")))
    assert size < 5_000      # about 1,200 tokens; every tool in full is about ten times that
    everything = {t.name for t in listed(build_server("all"))}
    assert set(mcp_lean.LEAN) | set(mcp_lean.SUMMARIES) == everything      # a new tool needs a line here
    more = next(t for t in tools if t.name == mcp_lean.MORE)
    assert all(f"{n.removeprefix('gulliver_')}: " in more.description for n in mcp_lean.SUMMARIES)


def test_lean_is_what_the_server_starts_with():
    assert mcp_server.DEFAULT_TOOLSET == "lean"


def test_short_schemas_name_real_arguments(server):
    full = {t.name: t.input_schema for t in listed(build_server("all"))}
    for tool in listed(server):
        if tool.name != mcp_lean.MORE:
            assert set(tool.input_schema["properties"]) <= set(full[tool.name]["properties"])
            assert tool.input_schema.get("required") == full[tool.name].get("required")


def test_more_gives_the_schema_then_calls_the_tool(server):
    schema = call(server, "gulliver_more", {"tool": "check"}).structured_content
    assert schema["status"] == "ok" and "unique" in schema["arguments"]["properties"]
    done = call(server, "gulliver_more", {"tool": "gulliver_check", "arguments": {"target": "users",
                                                                                  "unique": ["user_id"]}})
    assert done.is_error is False and done.structured_content["status"] == "ok"
    assert call(server, "gulliver_more", {"tool": "status"}).structured_content["budget"]      # no arguments to ask


def test_more_keeps_the_strict_argument_check(server):
    res = call(server, "gulliver_more", {"tool": "check", "arguments": {"tarrget": "users"}})
    assert res.is_error is True and "tarrget" in res.structured_content["error"]
    wrong = call(server, "gulliver_more", {"tool": "diff", "arguments": {"left": "a"}})
    assert wrong.is_error is True


@pytest.mark.parametrize("tool", ["run", "gulliver_run", "more", "nope", ""])
def test_more_does_not_call_listed_or_unknown_tools(server, tool):
    """gulliver_run stays a call of its own, so a client can ask its human about it by name."""
    res = call(server, "gulliver_more", {"tool": tool, "arguments": {"sql": "select 1"}})
    assert res.is_error is True and res.structured_content["status"] == "error"


def test_answers_drop_echoes_but_not_the_rows_or_the_warnings(server):
    res = call(server, "gulliver_run", {"sql": "select 1 as a, null as b, [] as c, 'x@example.com' as email"})
    data = res.structured_content
    assert json.loads(res.content[0].text) == data
    assert "sql" not in data and "sql_hash" not in data
    assert data["preview"] == [{"a": 1, "b": None, "c": "[]", "email": "x@example.com"}]
    assert data["untrusted"] is True and data["data_notice"] and data["data_warnings"]
    assert data["receipt_id"]


def test_a_blocked_answer_keeps_its_reasons(server):
    data = call(server, "gulliver_preflight", {"sql": "select * from events e, users u"}).structured_content
    assert data["status"] == "block" and data["gate"]["blocks"] and data["lint"][0]["fix"]


def test_compact_means_the_same():
    schema = {"title": "T", "type": "object", "properties": {
        "title": {"title": "Title", "anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
        "n": {"type": "integer", "default": 0}, "u": {"anyOf": [{"type": "string"}, {"type": "integer"}]}}}
    assert mcp_lean.compact(schema) == {"type": "object", "properties": {
        "title": {"type": "string"}, "n": {"type": "integer", "default": 0},
        "u": {"anyOf": [{"type": "string"}, {"type": "integer"}]}}}
