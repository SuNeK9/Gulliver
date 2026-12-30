"""Tests for the stdio language server: protocol framing and diagnostic parity with `lint_file`."""

from __future__ import annotations

import json
import subprocess
import sys
import time

from gulliver.lint_files import LintConfig, lint_file
from gulliver.lsp import diagnostics_for, handle, read_message


def _rpc(method: str, params: dict | None = None, ident: int | None = None) -> dict:
    msg = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    if ident is not None:
        msg["id"] = ident
    return msg


def _frame(msg: dict) -> bytes:
    body = json.dumps(msg).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def test_diagnostics_match_lint_file(tmp_path):
    sql = "select * from users where lower(email) = 'a@b.com'\n"
    file = tmp_path / "q.sql"
    file.write_text(sql, encoding="utf-8")
    found = lint_file(file, dialect="duckdb", config=LintConfig(), with_fixes=False)
    expected = [(f.rule, f.line - 1, f.col - 1, f.severity) for f in found.findings]
    got = diagnostics_for(sql, "file:///tmp/q.sql")
    assert [(d["code"], d["range"]["start"]["line"], d["range"]["start"]["character"],
             {1: "error", 2: "warn", 3: "info"}[d["severity"]]) for d in got] == expected
    assert all("codeDescription" in d for d in got)


def test_lifecycle_publishes_and_clears_diagnostics():
    docs: dict[str, str] = {}
    cfg = LintConfig()
    init = handle(_rpc("initialize", ident=1), docs, cfg, "duckdb")
    assert init[0]["result"]["capabilities"]["textDocumentSync"]["change"] == 1

    uri = "file:///tmp/q.sql"
    opened = handle(_rpc("textDocument/didOpen", {"textDocument": {"uri": uri, "text": "select * from t"}}),
                    docs, cfg, "duckdb")
    assert opened[0]["method"] == "textDocument/publishDiagnostics"
    assert opened[0]["params"]["diagnostics"]
    assert docs[uri] == "select * from t"

    changed = handle(_rpc("textDocument/didChange", {"textDocument": {"uri": uri},
                                                     "contentChanges": [{"text": "select 1"}]}),
                     docs, cfg, "duckdb")
    assert changed[0]["params"]["diagnostics"] == []

    saved = handle(_rpc("textDocument/didSave", {"textDocument": {"uri": uri}}), docs, cfg, "duckdb")
    assert saved[0]["params"]["diagnostics"] == []

    closed = handle(_rpc("textDocument/didClose", {"textDocument": {"uri": uri}}), docs, cfg, "duckdb")
    assert closed[0]["params"]["diagnostics"] == []
    assert uri not in docs


def test_unknown_method_returns_error():
    replies = handle(_rpc("textDocument/formatting", ident=7), {}, LintConfig(), "duckdb")
    assert replies[0]["error"]["code"] == -32601


def test_stdio_server_roundtrip():
    payload = (
        _frame(_rpc("initialize", ident=1))
        + _frame(_rpc("textDocument/didOpen", {"textDocument": {"uri": "file:///tmp/q.sql",
                                                             "text": "select * from t"}}))
        + _frame(_rpc("exit"))
    )
    proc = subprocess.run([sys.executable, "-m", "gulliver.cli", "lsp"], input=payload,
                          capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    import io

    stream = io.BytesIO(proc.stdout)
    first = read_message(stream)
    second = read_message(stream)
    assert first["id"] == 1 and "capabilities" in first["result"]
    assert second["method"] == "textDocument/publishDiagnostics"
    assert second["params"]["diagnostics"]


def test_thousand_line_buffer_is_fast():
    sql = "\n".join(f"select * from users where id = {i};" for i in range(1000))
    start = time.perf_counter()
    diagnostics = diagnostics_for(sql, "file:///tmp/big.sql")
    elapsed = time.perf_counter() - start
    assert diagnostics
    assert elapsed < 3.0, f"1000-line lint took {elapsed:.2f}s"
