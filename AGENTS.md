# AGENTS.md — flowmusic-cli

## Scope & Architecture
- Pure-HTTP Python CLI and 26-tool MCP server (`flowmusic` / `flowmusic-mcp`) for Google Flow Music (`https://www.flowmusic.app`). Uses active Chrome PKCE OAuth bootstrap + Supabase/REST/SSE (no resident browser or reCAPTCHA minting for daily commands).

## Commands
```bash
# Setup & test suite (0 credits, offline)
uv sync --extra dev
uv run pytest -q
uv lock --check

# Zero-credit live health checks
flowmusic auth status --json
flowmusic me --json
flowmusic credits --json
```

## Hard Boundaries
- Public repo: never commit tokens, cookies, `.env`, or local home paths; test state must stay isolated via `FLOWMUSIC_CLI_HOME`.
- Keep MCP spend-safety (`--no-spend`, `ProfileLease`, `SubmitAttempt`) intact; never silently trigger credit-spending endpoints (`generate`, `stems`, `remix`) in automated tests.
- Maintain Python 3.12 & 3.13 CI compatibility (`.github/workflows/ci.yml`).
