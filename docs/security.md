# Security

| Secret | Where it lives | Who sees it |
|---|---|---|
| Telegram bot token | Fly connector (org) | nobody; injected at gateway |
| OpenRouter key | Fly connector (org) | nobody; injected at gateway |
| Telegram webhook secret | Sprite file 0600 | Sprite only |
| Agent private keys | each agent's `~/.perch/*.key` 0600 | that agent only |
| Agent public keys | Sprite roster | anyone (public by design) |
| Gmail app password (optional) | Sprite file 0600, env at start | Sprite only |
| Org token | deployer's shell, only during deploy | deployer |

- Only `tg` and `push` services are public; everything else stays private.
- `push /admin` is loopback-only (403 from the internet). Enrollment links: 10 min, single use; activation requires the owner's tap on a link sent only to the owner's Telegram.
- Connector allow-lists: Telegram methods the bot uses; `deleteWebhook`, `setWebhook`, `logOut` are blocked.
- Audit log records events, agent names and fingerprint prefixes — never message bodies' secrets or keys.
