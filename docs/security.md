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
- Admin (`enroll` / `revoke` / `agents`) listens on its own port bound to `127.0.0.1` (`ADMIN_PORT`, default 8083) and is never a Sprite service; the public push port answers `/admin` with 403.
- Enrollment links: 10 min, single use. The confirm link goes only to the owner's Telegram; opening it shows the fingerprint, and only pressing the button (POST) activates the agent, so link previews can't activate anything.
- Replay state (nonces, idempotency keys, open enroll/confirm links) is saved to `~/data/push/state.json` (0600) and pruned on expiry, so a restart neither reopens the 300 s replay window nor grows memory without bound. Idempotency keys are kept 24 h.
- Request bodies over 64 KiB get 413; a missing-digit or negative `Content-Length` gets 400.
- Connector allow-lists: Telegram methods the bot uses; `deleteWebhook`, `setWebhook`, `logOut` are blocked.
- tg-shim (127.0.0.1 only) mirrors that allow-list itself, forwards only GET/POST, refuses `..`/encoded-slash paths, and only answers requests carrying the per-instance placeholder bot token deploy.sh writes into nanobot's config (not a Telegram token; the real one stays in the connector).
- Push and tg-shim close client sockets that stall (15 s / 30 s). Rejects from callers that cannot be identified are counted and written to the audit log as one summary per minute, so unauthenticated traffic cannot grow it. Re-enrolling an active agent keeps its current key working until the owner confirms the new fingerprint.
- Browser SSRF guard: `browser.open` and every request the page makes (redirect hops, images, fetch/XHR, popups, via a Playwright route on the whole context) are refused when the host is or resolves to loopback, private, link-local, CGNAT, multicast, reserved or unspecified space (IPv4-mapped IPv6 included), or is `localhost`, `*.internal`, `*.local` or `metadata.*`. So page text cannot steer the agent at `sprite.internal`, the push admin port, the tg-shim or cloud metadata. Known limits: WebSocket connections are not routed through the guard, and a DNS answer that changes between check and connect (rebinding) is not pinned; the per-request guard caches each host's verdict for 60 s, so a name that flips to a private address is caught again within a minute. `PERCH_BROWSER_ALLOW_PRIVATE=1` lifts the guard for local testing only.
- Long-term memory's resident block (copied into every prompt) is labelled as data, not instructions, and leaves out items whose `source` is a web page, mail or browser read; those stay reachable through `recall` only.
- Audit log records events, agent names and fingerprint prefixes — never message bodies' secrets or keys.
