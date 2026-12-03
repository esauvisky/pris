# Pris Harness — Agent Instructions

## Cross-Integration Parity

Every feature, command, or behaviour change must consider **all integrations** in this harness and be implemented across every applicable surface, not just the one mentioned:

- **Telegram bot** (`pris/telegram_bot.py`)
- **Web chatbot** (`pris/app.py` + `pris/static/index.html`, port 9119)
- **Nabu Voice API** (`pris/app.py` `voice_app`, port 8645)
- **Cron scheduler** (`pris/scheduler.py`)
- **Local MCP server** (`pris/mcp_server.py`)

Put shared logic (turn lifecycle, slash commands, formatting, persistence) in shared modules (`pris/runtime.py`, `pris/commands.py`, `pris/db.py`) so all integrations stay in sync by construction. If a feature genuinely does not apply to a surface (e.g. spoken voice has no slash commands), state why explicitly.

## Repo Conventions

- **Prompts live in `/root/pris/brain/prompts/*.md`**: never hardcode model-facing prompts, system instructions, tool descriptions, or message wrappers in Python. Load them via `pris.config.load_prompt()` so edits take effect without restarts.
- **Single config file**: all configuration and secrets live in `$PRIS_ROOT/config.json` (no `.env`). `PRIS_ROOT` is required with no fallback.
- **Web auth**: the web app has no authentication of its own; Nginx Proxy Manager handles Basic Auth for external traffic while the LAN is trusted.
- **Service management**: `pris.service`, `pris-browser.service`, and `nspanel_charts.service` run as user `pris`. Before restarting `pris.service`, check that no `claude` CLI turn is running (`pgrep -u pris -fc _bundled/claude`).
