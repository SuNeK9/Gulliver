"""`gulliver setup`: add the Gulliver MCP server to the agents on this machine.

Every agent keeps its MCP servers in its own file and format. This writes the entry in the right one, next to what is
already there: the file is parsed first, the old version is kept as `<file>.gulliver.bak`, other servers are left
alone, and a file that cannot be parsed safely (comments in JSON) is not touched; then you get the text to paste.
Passwords are never written: the note says which environment variable the agent must pass on.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import ConfigError, Settings, find_config_file, tomllib
from .discover import LOGIN_ENV

NAME = "gulliver"
EXTRAS = {"postgres": "postgres", "bigquery": "bigquery", "snowflake": "snowflake", "clickhouse": "clickhouse"}


def _plain(server: dict[str, Any]) -> dict[str, Any]:
    return dict(server)


def _stdio(server: dict[str, Any]) -> dict[str, Any]:
    return {"type": "stdio", **server}


def _copilot(server: dict[str, Any]) -> dict[str, Any]:
    return {"type": "local", **server, "env": {}, "tools": ["*"]}


def _opencode(server: dict[str, Any]) -> dict[str, Any]:
    return {"type": "local", "command": [server["command"], *server["args"]]}


@dataclass(frozen=True)
class Agent:
    title: str
    path: Callable[[Path, Path], Path]             # (home, project) -> its config file
    keys: tuple[str, ...]                          # where the servers live in that file
    entry: Callable[[dict[str, Any]], dict[str, Any]] = _plain
    writes: bool = True                            # False: only print the text (the file allows comments)
    seen: Callable[[Path, Path], bool] | None = None   # is this agent used here? default: its folder exists


def _desktop(home: Path, _project: Path) -> Path:
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming") / "Claude" / "claude_desktop_config.json"
    return home / ".config" / "Claude" / "claude_desktop_config.json"


def _env_home(var: str, folder: str, file: str) -> Callable[[Path, Path], Path]:
    return lambda home, _project: Path(os.environ.get(var) or home / folder) / file


AGENTS: dict[str, Agent] = {
    "claude-code": Agent("Claude Code (this project)", lambda _h, p: p / ".mcp.json", ("mcpServers",), _stdio,
                         seen=lambda h, p: (h / ".claude").is_dir() or (p / ".mcp.json").is_file()),
    "claude-desktop": Agent("Claude Desktop", _desktop, ("mcpServers",)),
    "codex": Agent("Codex", _env_home("CODEX_HOME", ".codex", "config.toml"), ("mcp_servers",)),
    "copilot": Agent("GitHub Copilot CLI", _env_home("COPILOT_HOME", ".copilot", "mcp-config.json"), ("mcpServers",),
                     _copilot),
    "cursor": Agent("Cursor", lambda h, _p: h / ".cursor" / "mcp.json", ("mcpServers",)),
    "gemini": Agent("Gemini CLI", lambda h, _p: h / ".gemini" / "settings.json", ("mcpServers",)),
    "kiro": Agent("Kiro", lambda h, _p: h / ".kiro" / "settings" / "mcp.json", ("mcpServers",),
                  seen=lambda h, _p: (h / ".kiro").is_dir()),
    "opencode": Agent("opencode", lambda h, _p: h / ".config" / "opencode" / "opencode.jsonc", ("mcp", "servers"),
                      _opencode, writes=False),
    "vscode": Agent("VS Code (this project)", lambda _h, p: p / ".vscode" / "mcp.json", ("servers",), _stdio),
    "windsurf": Agent("Windsurf", lambda h, _p: h / ".codeium" / "windsurf" / "mcp_config.json", ("mcpServers",)),
    "zed": Agent("Zed", lambda h, _p: h / ".config" / "zed" / "settings.json", ("context_servers",), writes=False),
}


def server_command(settings: Settings, dsn: str | None = None, config: str | None = None,
                   which: Callable[[str], str | None] = shutil.which) -> dict[str, Any]:
    """The command that starts the MCP server with this configuration, and the drivers its connections need."""
    path = find_config_file(config)
    if dsn:
        from .discover import safe_dsn

        if safe_dsn(dsn)[1] if "://" in dsn else re.search(r"pass(word|wd)?\s*=", dsn, re.I):
            raise ConfigError("The DSN holds a password, and setup does not write passwords into agent files. Leave it "
                              "out of the DSN and set it in the environment (PGPASSWORD, CLICKHOUSE_PASSWORD, ...).")
        args = ["--dsn", dsn if "://" in dsn else os.path.abspath(dsn)]
    elif path is not None:
        args = ["--config", str(Path(path).resolve())]
    else:
        raise ConfigError("There is no gulliver.toml here and no --dsn, so the agent would get an empty database. Run "
                          "gulliver discover --write first, or give --dsn.")
    extras = sorted({EXTRAS[c.engine] for c in settings.connections.values() if c.engine in EXTRAS})
    if which("uvx"):
        return {"command": "uvx", "args": ["gulliver-mcp" + (f"[{','.join(extras)}]" if extras else ""), *args]}
    return {"command": sys.executable, "args": ["-m", "gulliver.mcp_server", *args]}


def _nested(keys: tuple[str, ...], entry: Any) -> dict[str, Any]:
    out: Any = {NAME: entry}
    for key in reversed(keys):
        out = {key: out}
    return out


def _toml_block(entry: dict[str, Any], env: list[str]) -> str:
    args = ", ".join(json.dumps(a, ensure_ascii=False) for a in entry["args"])
    lines = [f"[mcp_servers.{NAME}]", f"command = {json.dumps(entry['command'], ensure_ascii=False)}", f"args = [{args}]"]
    if env:     # Codex passes on only the variables it is told to
        lines.append("env_vars = [" + ", ".join(json.dumps(v) for v in env) + "]")
    return "\n".join(lines) + "\n"


def snippet(agent: Agent, server: dict[str, Any], env: list[str]) -> str:
    entry = agent.entry(server)
    if agent.keys == ("mcp_servers",):
        return _toml_block(entry, env)
    return json.dumps(_nested(agent.keys, entry), indent=2, ensure_ascii=False) + "\n"


def _write(path: Path, text: str) -> str | None:
    """Replace the file in one step and keep the old one. Returns the backup's path."""
    path = Path(os.path.realpath(path))      # follow a symlink (dotfiles), do not replace it
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if path.exists():
        backup = f"{path}.gulliver.bak"
        shutil.copy2(path, backup)
    handle, tmp = tempfile.mkstemp(dir=path.parent, prefix=".gulliver-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        if backup:
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return backup


def _merged(agent: Agent, old: str, server: dict[str, Any], env: list[str], force: bool) -> tuple[str, str]:
    """(what happened, the new text). Raises ValueError when the file is not safe to change."""
    entry = agent.entry(server)
    if agent.keys == ("mcp_servers",):
        data = tomllib.loads(old)
        current = (data.get("mcp_servers") or {}).get(NAME)
        block = _toml_block(entry, env)
        if current is None:
            return "added", old + ("" if not old or old.endswith("\n") else "\n") + ("\n" if old.strip() else "") + block
        if current == tomllib.loads(block)["mcp_servers"][NAME]:
            return "already there", old
        raise ValueError("it has another [mcp_servers.gulliver] section; change that one by hand")
    data = json.loads(old) if old.strip() else {}
    if not isinstance(data, dict):
        raise ValueError("it is not a JSON object")
    here = data
    for key in agent.keys:
        here = here.setdefault(key, {})
        if not isinstance(here, dict):
            raise ValueError(f'"{key}" in it is not an object')
    if here.get(NAME) == entry:
        return "already there", old
    if NAME in here and not force:
        raise ValueError("it has another gulliver server; use --force to replace that one")
    done = "replaced" if NAME in here else "added"
    here[NAME] = entry
    return done, json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def setup(settings: Settings, agents: list[str] | None = None, every: bool = False, dry_run: bool = False,
          force: bool = False, dsn: str | None = None, config: str | None = None, home: Path | None = None,
          project: Path | None = None, which: Callable[[str], str | None] = shutil.which) -> dict[str, Any]:
    home, project = home or Path.home(), project or Path.cwd()

    def used(agent: Agent) -> bool:
        return agent.seen(home, project) if agent.seen else agent.path(home, project).parent.is_dir()

    found = [name for name, agent in AGENTS.items() if used(agent)]
    if not agents and not every:
        return {"status": "ok", "agents": [{"agent": n, "title": a.title, "detected": n in found,
                                            "file": str(a.path(home, project))} for n, a in AGENTS.items()],
                "next_step": "Add Gulliver to one: gulliver setup " + (found[0] if found else "claude-code") +
                             ". Or to every detected one: gulliver setup --all."}
    unknown = [a for a in agents or [] if a not in AGENTS]
    if unknown:
        return {"status": "error", "error": f"Unknown agent(s): {', '.join(unknown)}.",
                "next_step": f"Use one of: {', '.join(AGENTS)}. For another MCP client, run gulliver setup cursor "
                             "--dry-run and use that JSON."}
    server = server_command(settings, dsn=dsn, config=config, which=which)
    env = sorted({LOGIN_ENV[c.engine] for c in settings.connections.values() if c.engine in LOGIN_ENV})
    results = []
    for name in dict.fromkeys(agents or found):
        agent = AGENTS[name]
        path = agent.path(home, project)
        item: dict[str, Any] = {"agent": name, "title": agent.title, "file": str(path)}
        results.append(item)
        if dry_run or not agent.writes:
            item.update(result="shown only" if dry_run else "add this yourself", snippet=snippet(agent, server, env))
            continue
        try:
            old = path.read_text(encoding="utf-8-sig") if path.exists() else ""
            done, text = _merged(agent, old, server, env, force)
            item["result"] = done
            if done != "already there":
                backup = _write(path, text)
                if backup:
                    item["backup"] = backup
        except (OSError, ValueError) as exc:       # ValueError: also broken JSON, broken TOML, not UTF-8
            why = "it is not plain JSON (comments?)" if isinstance(exc, json.JSONDecodeError) else str(exc)
            item.update(result="not changed", reason=why, snippet=snippet(agent, server, env))
    failed = [r for r in results if r["result"] == "not changed"]
    out: dict[str, Any] = {"status": "warn" if failed else "ok", "agents": results, "server": server}
    if env:
        out["set_env"] = env
    out["next_step"] = ("Nothing was detected; name an agent, for example gulliver setup cursor." if not results else
                        "Run it again without --dry-run to write this." if dry_run else
                        "Paste the text below into the files that were not changed." if failed else
                        "Restart the agent, then ask it: which tables are the biggest?")
    return out


def render_text(result: dict[str, Any]) -> str:
    if result.get("status") == "error":
        return f"error: {result['error']}\nnext: {result['next_step']}"
    lines = []
    for item in result["agents"]:
        if "result" not in item:
            lines.append(f"{'*' if item['detected'] else ' '} {item['agent']:15} {item['title']:28} {item['file']}")
            continue
        lines.append(f"{item['title']}: {item['result']} ({item['file']})" +
                     (f": {item['reason']}" if item.get("reason") else ""))
        if item.get("snippet"):
            lines += ["", item["snippet"]]
    if any("detected" in item for item in result["agents"]):
        lines.append("\n* = found on this machine")
    if result.get("set_env"):
        lines.append(f"Set {', '.join(result['set_env'])} in the environment the agent starts from; setup never writes "
                     "passwords.")
    lines.append(f"next: {result['next_step']}")
    return "\n".join(lines)
