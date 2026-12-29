# Find your databases, add Gulliver to every agent

```bash
gulliver discover            # which databases does this project use?
gulliver discover --write    # write gulliver.toml for them
gulliver setup               # which agents are on this machine?
gulliver setup --all         # add the MCP server to each of them
```

## `gulliver discover`

Looks in four places: environment variables (`DATABASE_URL`, `PGHOST`, `SNOWFLAKE_ACCOUNT`, `BIGQUERY_PROJECT`,
`CLICKHOUSE_HOST`, `SQLITE_PATH`, ...), a `.env` file in the current folder, dbt's `profiles.yml` (in the project, in
`DBT_PROFILES_DIR` or in `~/.dbt`), and DuckDB and SQLite files up to
three folders deep (recognised by their content, not their name).

- Passwords are never printed and never written. The result names the environment variable to set instead, such as
  `PGPASSWORD`.
- Nothing is connected to, unless you add `--test`: that opens each one read-only and counts its tables.
- `--write` never overwrites a `gulliver.toml` that is there.
- A database Gulliver has no engine for is listed, and left out of the file.
- `profiles.yml` is read with a small parser that knows nested keys and `env_var()`. Anchors, lists and other Jinja
  are skipped.

This is a command for the terminal, not an MCP tool: which databases an agent may reach is for a human to decide.

## `gulliver setup`

| Agent | Name | File |
|---|---|---|
| Claude Code | `claude-code` | `.mcp.json` in the project |
| Claude Desktop | `claude-desktop` | `claude_desktop_config.json` |
| Codex | `codex` | `~/.codex/config.toml` |
| GitHub Copilot CLI | `copilot` | `~/.copilot/mcp-config.json` |
| Cursor | `cursor` | `~/.cursor/mcp.json` |
| Gemini CLI | `gemini` | `~/.gemini/settings.json` |
| Kiro | `kiro` | `~/.kiro/settings/mcp.json` |
| VS Code | `vscode` | `.vscode/mcp.json` in the project |
| Windsurf | `windsurf` | `~/.codeium/windsurf/mcp_config.json` |
| opencode, Zed | `opencode`, `zed` | printed, for you to paste: these files may hold comments |

- The other servers and settings in the file stay. The old version is kept as `<file>.gulliver.bak`.
- A file that is not plain JSON or TOML is not touched; you get the text to paste.
- A `gulliver` entry that is already there and differs is only replaced with `--force` (in JSON files).
- `--dry-run` prints everything and writes nothing.
- The entry starts `uvx gulliver-mcp` with the drivers your connections need and the full path of your
  `gulliver.toml`. Without `uvx` on the machine it uses the Python that runs Gulliver.
- Passwords are refused in `--dsn` and never written. Set them in the environment the agent starts from. For Codex the
  entry names the variables to pass on (`env_vars`).

Another MCP client? Most accept the JSON of `gulliver setup cursor --dry-run`.
