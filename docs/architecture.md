# Architecture

```
 You (Telegram) ──HTTPS──▶ tg service (public, secret-header check)
                              │  nanobot (webhook mode, cron off)
                              │     ├─ tg-shim 127.0.0.1:8090 ─▶ Sprites gateway ─▶ tg-bot connector ─▶ api.telegram.org
                              │     └─ model calls ───────────▶ Sprites gateway ─▶ openrouter connector
 Other agents ──signed POST──▶ push service (public, Ed25519)
                              ├─ store jsonl (persistent disk)
                              └─ blocked/question ─▶ gateway sendMessage ─▶ your Telegram
 Fly Sprite: sleeps after 30 s idle, wakes on request (~1.5–2 s), keeps processes in memory.
```
- No API key lives in the Sprite: connectors inject credentials at the gateway; allow-lists restrict paths.
- Scheduled work goes to Sprite Automations (nanobot's internal cron is disabled because it can't run while asleep).
- Memory: perch-memory (stdio MCP server, SQLite + FTS5 trigram on the persistent disk, Chinese/English search, dedupe, supersede/forget with history, secret filter); pinned/importance-3 items are mirrored into the workspace MEMORY.md so they are in every turn.
- Context: 270,000-token window; overflow or 15 idle minutes → full-summary checkpoint.

## Task board, relationship graph and patrol (v0.1.8)

- The same `perch-memory` MCP server (one SQLite file on the Sprite's disk) now also holds the owner's **task board** (`task_add / task_update / task_list / task_get`, statuses open·doing·blocked·done·dropped, every change logged) and a **relationship graph** (`relate / unrelate / graph`: people, projects, orgs, places and how they connect). Task `subject` and memory `subject` name the same graph entities, so "what is 凛凛 involved in" joins edges, open tasks and memories in one call.
- Open tasks are mirrored into the resident block of `MEMORY.md`, so the agent sees what is pending in every conversation without a tool call.
- **Patrol** (`perch_patrol.py`) runs as a Sprite Automation (`deploy.sh --patrol`, saved paused, default 09:00 and 21:00 Asia/Shanghai). It reads the board directly (no LLM), and sends the owner at most one short Telegram message about overdue, due-today, blocked or stale tasks, at most once per day for the same set. The owner answers the bot ("T3 做完了") and the agent updates the board.

## Browser (v0.1.9)

- `perch-browser` is a stdio MCP server (`sprite/perch_browser.py`, 11 tools: open/snapshot/click/click_at/type/press/scroll/wait_for/screenshot/tabs/mode) registered as `tools.mcpServers.browser`, only when deployed with `--browser`.
- One lazily-started Chromium shares a persistent profile on the Sprite's disk (`~/data/browser/profile`); headed mode uses Xvfb. Every action returns a receipt with `error_code`/`retry`; stale refs, blocked pages and human checks stop the action instead of guessing or bypassing.
- `perch-mail` is a stdio MCP server (`sprite/perch_mail.py`, 4 read-only tools: folders/recent/search/read) registered as `tools.mcpServers.mail`, only when deployed with `--email`. nanobot's email channel only turns new mail from an allowed sender into a chat turn (and ignores mail from the bot's own address); these tools let the agent look into the mailbox on the owner's request, over IMAP with EXAMINE and BODY.PEEK only.
- The browser holds no API key; screenshots stay as local files and are returned by path.
