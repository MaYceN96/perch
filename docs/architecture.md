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
- Context: 270,000-token window; overflow or 15 idle minutes → full-summary checkpoint.
