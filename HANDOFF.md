# Handoff

**Done:** server, publisher and Stop hook, MCP adapter, connect/disconnect, tests, setup guide (README.md).

**Test:** `.venv/bin/pytest -q` (34 tests: real Git, HTTP, hook and MCP processes).

**Layout** (`src/gomhub`): `policy` sharing rules (used by client and server), `store` SQLite, `server` HTTP API,
`client`, `config` per-user settings, `publisher` snapshot and hook, `mcp_server`, `install`, `cli`.

**Decision:** the hook, scope and token are per-user, outside the shared project, because that project tracks its
`.claude/settings.local.json`. No project changes are needed.

**Not tested here:** macOS, Windows, a live Claude Code session firing the hook, and access between machines.

**Next:**
1. Install on the host Mac and connect it (README 1-3).
2. The team chooses a private network or HTTPS host (README 4).
3. Two-person live test (README 5), then add the third person.

**Deferred:** dashboard, notifications, background agents, automatic edits.
