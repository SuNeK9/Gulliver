"""A small Language Server Protocol adapter for Gulliver's scale lint (stdio).

    gulliver lsp

Speaks JSON-RPC 2.0 over stdin/stdout with Content-Length framing. Starts with diagnostics
only: `textDocument/didOpen`, `didChange`, `didSave` and `didClose` lint the open SQL buffer
with the same positions, ignores and [lint] config as `gulliver lint FILE`, and publish
`textDocument/publishDiagnostics` with the rule URL in each diagnostic's codeDescription.
Nothing else is imported until `run_lsp()` is called, so the CLI stays fast.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from .lint_report import HELP_URI, RULE_DOCS

SEVERITY = {"error": 1, "warn": 2, "info": 3}
SERVER_INFO = {"name": "gulliver-lsp", "version": "0.1.0"}


def read_message(stream: Any) -> dict[str, Any] | None:
    length = 0
    while True:
        line = stream.readline()
        if not line:
            return None
        if isinstance(line, bytes):
            line = line.decode("ascii", errors="replace")
        line = line.strip()
        if not line:
            break
        if line.lower().startswith("content-length:"):
            try:
                length = int(line.split(":", 1)[1].strip())
            except ValueError:
                return None
    if not length:
        return None
    body = stream.read(length)
    if isinstance(body, bytes):
        body = body.decode("utf-8", errors="replace")
    try:
        return json.loads(body)
    except ValueError:
        return None


def write_message(stream: Any, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    stream.flush()


def diagnostics_for(text: str, uri: str, config: Any = None, dialect: str = "duckdb") -> list[dict[str, Any]]:
    """Lint an in-memory SQL buffer and turn findings into LSP diagnostics."""
    from .lint_files import lint_file, load_lint_config

    cfg = config or load_lint_config()
    suffix = ".sql"
    try:
        from urllib.parse import unquote, urlparse

        path = Path(unquote(urlparse(uri).path)).name or "untitled.sql"
        if path.endswith(".sql"):
            suffix = ""
    except ValueError:
        pass
    with tempfile.TemporaryDirectory() as tmp:
        file = Path(tmp) / ("buffer" + suffix)
        file.write_text(text, encoding="utf-8")
        result = lint_file(file, dialect=dialect, config=cfg, with_fixes=False)
    out: list[dict[str, Any]] = []
    for finding in result.findings:
        start = {"line": max(0, finding.line - 1), "character": max(0, finding.col - 1)}
        end = {"line": max(0, finding.end_line - 1), "character": max(0, finding.end_col - 1)}
        if (end["line"], end["character"]) < (start["line"], start["character"]):
            end = start
        item: dict[str, Any] = {
            "range": {"start": start, "end": end},
            "severity": SEVERITY.get(finding.severity, 3),
            "code": finding.rule,
            "source": "gulliver",
            "message": f"{finding.rule} {finding.name}: {finding.message}\nFix: {finding.fix}",
        }
        if finding.rule in RULE_DOCS:
            item["codeDescription"] = {"href": f"{HELP_URI}#{finding.rule.lower()}"}
        out.append(item)
    return out


def handle(msg: dict[str, Any], docs: dict[str, str], config: Any, dialect: str) -> list[dict[str, Any]]:
    """Return the messages to send for one request or notification."""
    method = msg.get("method")
    ident = msg.get("id")
    params = msg.get("params") or {}
    replies: list[dict[str, Any]] = []

    def respond(result: Any) -> None:
        if ident is not None:
            replies.append({"jsonrpc": "2.0", "id": ident, "result": result})

    if method == "initialize":
        respond({
            "capabilities": {"textDocumentSync": {"openClose": True, "change": 1, "save": {"includeText": False}}},
            "serverInfo": SERVER_INFO,
        })
    elif method == "initialized" or method == "shutdown":
        respond(None)
    elif method == "exit":
        return replies
    elif method == "textDocument/didOpen":
        doc = params.get("textDocument") or {}
        uri = doc.get("uri", "")
        docs[uri] = doc.get("text", "")
        replies.append({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                        "params": {"uri": uri, "diagnostics": diagnostics_for(docs[uri], uri, config, dialect)}})
    elif method == "textDocument/didChange":
        doc = params.get("textDocument") or {}
        uri = doc.get("uri", "")
        for change in params.get("contentChanges") or []:
            docs[uri] = change.get("text", "")
        replies.append({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                        "params": {"uri": uri, "diagnostics": diagnostics_for(docs[uri], uri, config, dialect)}})
    elif method == "textDocument/didSave":
        uri = (params.get("textDocument") or {}).get("uri", "")
        if uri in docs:
            replies.append({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                            "params": {"uri": uri, "diagnostics": diagnostics_for(docs[uri], uri, config, dialect)}})
    elif method == "textDocument/didClose":
        uri = (params.get("textDocument") or {}).get("uri", "")
        docs.pop(uri, None)
        replies.append({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                        "params": {"uri": uri, "diagnostics": []}})
    elif ident is not None:
        replies.append({"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"Method not found: {method}"}})
    return replies


def run_lsp(dialect: str = "duckdb") -> int:
    from .lint_files import load_lint_config

    try:
        config = load_lint_config()
    except Exception:
        config = None
    docs: dict[str, str] = {}
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        msg = read_message(stdin)
        if msg is None:
            return 0
        for reply in handle(msg, docs, config, dialect):
            write_message(stdout, reply)
        if msg.get("method") == "exit":
            return 0
