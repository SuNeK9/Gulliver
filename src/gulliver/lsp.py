"""A small Language Server Protocol adapter for Gulliver's scale lint (stdio).

    gulliver lsp

Speaks JSON-RPC 2.0 over stdin/stdout with Content-Length framing. Open buffers use the
same lint rules and ignores as `gulliver lint FILE`. On request, `textDocument/codeAction`
offers the exact same-rows edits verified by the file linter.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .lint_report import HELP_URI, RULE_DOCS

if TYPE_CHECKING:
    from .lint_files import Edit, FileFinding, FileResult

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


def _lint_buffer(text: str, uri: str, config: Any, dialect: str, *, fix_range: dict | None = None) -> FileResult:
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
    line_range = None
    if fix_range is not None:
        line_range = (fix_range["start"]["line"] + 1, fix_range["end"]["line"] + 1)
    with tempfile.TemporaryDirectory() as tmp:
        file = Path(tmp) / ("buffer" + suffix)
        file.write_text(text, encoding="utf-8", newline="")
        return lint_file(file, dialect=dialect, config=cfg, with_fixes=fix_range is not None, line_range=line_range)


def _range(span: FileFinding | Edit, lines: list[str]) -> dict[str, Any]:
    """File columns count code points after the BOM. LSP counts UTF-16 units in the buffer."""
    def position(line: int, col: int) -> dict[str, int]:
        if line == 1 and lines[0].startswith("\ufeff"):
            col += 1
        prefix = lines[line - 1][:col - 1]
        return {"line": line - 1, "character": len(prefix.encode("utf-16-le")) // 2}

    return {"start": position(span.line, span.col), "end": position(span.end_line, span.end_col)}


def _diagnostic(finding: FileFinding, lines: list[str]) -> dict[str, Any]:
    item: dict[str, Any] = {
        "range": _range(finding, lines),
        "severity": SEVERITY.get(finding.severity, 3),
        "code": finding.rule,
        "source": "gulliver",
        "message": f"{finding.rule} {finding.name}: {finding.message}\nFix: {finding.fix}",
    }
    if finding.rule in RULE_DOCS:
        item["codeDescription"] = {"href": f"{HELP_URI}#{finding.rule.lower()}"}
    return item


def diagnostics_for(text: str, uri: str, config: Any = None, dialect: str = "duckdb") -> list[dict[str, Any]]:
    """Lint an in-memory SQL buffer and turn findings into LSP diagnostics."""
    result = _lint_buffer(text, uri, config, dialect)
    lines = text.split("\n")
    return [_diagnostic(f, lines) for f in result.findings]


def _overlaps(selection: dict, span: dict) -> bool:
    def point(pos: dict) -> tuple[int, int]:
        return pos["line"], pos["character"]

    start, end = point(selection["start"]), point(selection["end"])
    left, right = point(span["start"]), point(span["end"])
    if start == end:  # cursor
        return left <= start < right
    return start < right and left < end


def _code_actions(params: dict, docs: dict[str, str], config: Any, dialect: str) -> list[dict]:
    uri = (params.get("textDocument") or {}).get("uri")
    context = params.get("context") or {}
    only = context.get("only")
    if uri not in docs or not params.get("range") or (only is not None and "quickfix" not in only):
        return []

    text = docs[uri]
    result = _lint_buffer(text, uri, config, dialect, fix_range=params["range"])
    if not result.fixes:
        return []
    lines = text.split("\n")
    by_statement: dict[int, list[FileFinding]] = {}
    for finding in result.findings:
        by_statement.setdefault(finding.statement, []).append(finding)
    ignored = {(f.statement, f.rule) for f in result.ignored}
    actions = []
    for fix in result.fixes:
        # The file linter verifies all edits together. Never apply a subset or edit an ignored occurrence.
        if not fix.placed or not fix.edits or any((fix.statement, rule) in ignored for rule in fix.rules):
            continue
        related = [_diagnostic(f, lines) for f in by_statement[fix.statement] if f.rule in fix.rules]
        if not any(_overlaps(params["range"], d["range"]) for d in related):
            continue
        edits = [{"range": _range(e, lines), "newText": e.after} for e in fix.edits]
        actions.append({
            "title": f"Fix {', '.join(fix.rules)} in this statement (same rows)",
            "kind": "quickfix",
            "diagnostics": related,
            "edit": {"changes": {uri: edits}},
        })
    return actions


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
            "capabilities": {
                "textDocumentSync": {"openClose": True, "change": 1, "save": {"includeText": False}},
                "codeActionProvider": {"codeActionKinds": ["quickfix"]},
            },
            "serverInfo": SERVER_INFO,
        })
    elif method == "initialized" or method == "shutdown":
        respond(None)
    elif method == "exit":
        return replies
    elif method == "textDocument/codeAction":
        respond(_code_actions(params, docs, config, dialect))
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
