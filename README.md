# Perch — a personal agent that lives on a Fly Sprite

[![repo](https://img.shields.io/badge/github-MaYceN96%2Fperch-black?logo=github)](https://github.com/MaYceN96/perch) [![license](https://img.shields.io/badge/license-MIT-blue)](LICENSE) ![runs on](https://img.shields.io/badge/runs%20on-Fly%20Sprites%202-8b5cf6)

**EN** · Perch is a Telegram-first personal agent that runs on your own [Fly.io Sprite](https://docs.fly.io/sprites/). It sleeps when idle, wakes in ~2 s when you message it, reaches Telegram and your model only through **Sprites connectors** (no API keys inside the Sprite), and gives your other agents a signed one-line **push** channel straight to your phone.

**中文** · Perch 是一个以 Telegram 为入口、跑在你自己 Fly Sprite 上的私人 agent。空闲即睡、来消息约 2 秒唤醒；Telegram 与模型都只经 **Sprites connector** 访问（Sprite 里不放任何 key）；还给你的其他 agent 一条签名的一行式 **push** 通道，直达你手机。

![Perch demo: hello on Telegram → reply → enroll an agent → signed push → it lands in Telegram](docs/demo.gif)

*Illustrated flow (composited frames, not a screen recording). The same flow ran live on Telegram on 2026-12-27.*

## 1. What you get / 你会得到
- Telegram bot only you can talk to (owner ID allow-list) · 只认你一个人的 TG bot
- Memory compression & single-thread context tuning: a 270k-token context window by default (`CONTEXT_WINDOW=270000` in the `deploy.sh` defaults, substituted into the `__CTX__` placeholder in `sprite/nanobot.config.template.json` at deploy time), with resident long-term memory items mirrored into MEMORY.md, which nanobot loads into every conversation · 默认 27 万上下文（deploy.sh 默认值 `CONTEXT_WINDOW=270000`，部署时替换进模板的 `__CTX__`），常驻长期记忆镜像进 MEMORY.md、每轮对话都会读入
  - Note: the 15 idle minutes full-summary behavior is not configured in this repo's template files; it relies on the base nanobot runtime if enabled there. · 注：空闲 15 分钟全量摘要不在本仓模板里配置，取决于底层 nanobot 运行时是否开启
- Push: any agent can `perch-push question T-12 "need a decision"` → it lands in your Telegram · 其他 agent 一行命令推送到你 TG
- Optional email (IMAP/SMTP) behind a send gate: a mail leaves only after you tap Send email on the exact mail in Telegram · 可选邮箱，有发信闸门：你在 TG 里对那封原文点 Send email 才会发出

## 2. Prerequisites / 前置
- Fly.io account with **Sprites 2** turned on (Org Settings → Sprites → Turn on Sprites 2)
- `flyctl` ≥ 0.5.34, `curl`, `jq`
- A Telegram bot token from @BotFather, and your numeric Telegram ID (@userinfobot)
- An OpenRouter API key

## 3. Two dashboard steps / 控制台两步
Connectors are created in the Fly dashboard (the key never touches your machine or the Sprite):
1. **Custom API connector** for Telegram — base URL `https://api.telegram.org`, auth `url_path`, template `/bot{token}`, paste your bot token. Name it `tg-bot`.
2. **OpenRouter connector** (bring your own key). Name it `openrouter`.
3. For both: access policy → Sprite labels → `perch`.

## 4. Deploy / 部署
```bash
cp .env.example .env      # fill FLY_ORG, OWNER_TG_ID (and SPRITES_TOKEN for endpoint allow-lists)
./deploy.sh
```
The script creates the Sprite, installs Perch, registers two services (`tg`, `push`), makes **only those two** public, sets the Telegram webhook, locks connector endpoints to an allow-list, and runs checks.

## 5. Check / 验收
Say “hello” to your bot in Telegram. It replies. 在 TG 跟 bot 说“你好”，它会回你。

## 6. Connect another agent / 接入其他 agent
```bash
# on the other agent's machine
client/perch-keygen my-agent            # private key stays in ~/.perch (0600); prints the public key
# in Telegram, tell your bot:  /enroll my-agent   → it replies with a one-time link (10 min)
client/perch-enroll <link> my-agent     # or open the link and paste the PUBLIC key once
# your bot sends you a confirm link — tap it
PERCH_URL=<your push base> PERCH_AGENT=my-agent client/perch-push question T-12 "Upgrade to headed browser?"
```
`blocked` / `question` reach your Telegram; `progress` / `done` / `fyi` are stored silently.

## 7. Revoke & security / 吊销与安全
- Tell your bot `/revoke my-agent` — effective immediately.
- Perch stores **public keys only**; there is no shared secret to leak. Requests are Ed25519-signed with a 300 s window, nonce replay protection and 30 msg/min per agent.
- See [docs/security.md](docs/security.md).

## 8. Optional email / 可选邮箱
Run `./deploy.sh --email` (or set `GMAIL_ADDR` and `GMAIL_APP_PASSWORD` in your shell for a non-interactive run) — it asks for your Gmail address and an app password (hidden input), writes the password to the Sprite with mode 0600 (never to a local file), and turns on the email channel. Outgoing mail is shown to you in Telegram as a draft first; after you reply “send”, Perch's send gate holds the mail and posts the exact recipient, subject and body to you with two buttons; it goes out only when you tap Send email (Don't send discards it; unanswered drafts expire after 30 minutes). See [docs/security.md](docs/security.md) for what the gate does and does not cover.

## 9. Architecture / 架构
[docs/architecture.md](docs/architecture.md) · tool-call contract: [docs/contract.md](docs/contract.md) · demo walkthrough: [docs/demo.md](docs/demo.md)

## 10. What has been verified / 已验证范围
- `deploy.sh` v0.1.3 was run exactly as written in §4 on a fresh Sprite (exit 0): Sprite create, upload, install, connectors, services, public URLs, and all checks (`getMe` 200, public `tg` without secret 403, public `/admin` 403); a forged Telegram update completed a model turn; a pending push agent was refused (401).
- Steps 7 (setWebhook) and 8 (allow-lists) were **skipped** in that run because the test shared a live bot and its connectors; the same commands were verified separately on the live bot (setWebhook ok; allow-list: `getMe` 200, `deleteWebhook` 403).
- `--email` (v0.1.5) is implemented; its from-scratch run used a dummy password, so it verifies the plumbing (file 0600, config, restart), not a live Gmail login. The live Gmail login was verified on the team bot.

- v0.1.6 hardening (admin on a loopback-only port, persisted replay state, confirm by POST, `Content-Length` checks, file-download routing) passed a from-scratch run on a throwaway Sprite (webhook and allow-list steps skipped, as above): admin answers only on `127.0.0.1`, the public `/admin` is 403; a confirm link opened twice stays pending and only the POST activates it; a replayed nonce and a repeated `idem` are still refused/deduplicated after a service restart; `Content-Length` −5 / `abc` → 400, oversize → 413 (checked inside the Sprite; the public edge waits for the body instead); file downloads without `TG_FILE_CONNECTOR` → 501.

- Browser (v0.1.9, `--browser`): the MCP tool passed its contract tests (27/27, including the four pre-recording gate fixes and the scroll-clears-screenshot-binding fix) and a from-scratch `./deploy.sh --patrol --browser` run on a throwaway Sprite (exit 0; memory 14 + browser 11 tools registered; the agent called the browser tools directly and read a real Chinese page; a Chinese screenshot was visually reviewed). Not yet verified: driving it from a live Telegram chat — that is the first online acceptance check after upgrading a live instance.
- v0.1.10 hardening (browser SSRF guard on `open` and on every request the page makes, stable element identity and no duplicate snapshot refs, socket timeouts, tg-shim method allow-list / GET-POST only / per-instance placeholder token, push notice caps, patrol dry-run that leaves state alone, memory fixes): browser 71, memory 77, patrol 11, push + shim 38 tests pass, including real-Chromium cases; a from-scratch run on a throwaway Sprite opened a public page and was refused `127.0.0.1` and `sprite.internal`. Known limits: WebSocket connections bypass the guard, DNS answers are re-checked every 60 s rather than pinned. Live Telegram use of v0.1.10 is not yet verified.
- Send gate (email): 24 tests against nanobot 0.5.1's real channel classes; a from-scratch `--email` run with a dummy password showed the gate on, no gate when email is off, refusal to start when the owner is unknown, and no sending from the CLI. Not yet verified: a real Send email tap from Telegram to a real mailbox. (The first live try showed that a typed `/send <id>` never reached the gate — Telegram marks it as a bot command, which nanobot's message handler skips; the gate now sits on the Telegram application itself and the tests drive real updates through it.)

- Mail reading (`--email`, perch_mail.py): 54 tests drive the real `imaplib` client against a local IMAP server that records every command — list / search (Gmail syntax and Chinese words) / read, HTML to text, attachments by name only, and proof that only EXAMINE and BODY.PEEK reads ever reach the server. Not yet verified: a live Gmail mailbox.
- Push-to-session bridge (perch_pushbridge.py, push v0.3.3): verified pushes are delivered into Perch's main Telegram session as channel="system" turns; in the demo video Perch receives the wawan2 push in-session, reasons over it, and creates tasks from it. 22 bridge tests on nanobot 0.5.1's real bus and `TelegramChannel.start`, and push + shim 45 (spool written only after verification, 0600, cap, switch-off, session-only mode).

## 11. Known limits / 已知限制
- Fly Free plan: 3 Sprites per org. Sprites run in `iad` only.
- Endpoint allow-lists need an org token (API only). Without it Perch still works.
- Public service hostnames include your org slug — don’t post them.
- v0.1.8 (memory layer + task board / relations graph + patrol, cumulative on v0.1.7) passed a from-scratch run on a throwaway Sprite (7/7 checks): memory persists across sessions and restarts, secret-looking values are refused, task and relation flows work across fresh sessions, and the patrol automation's dry-run reports overdue/blocked work without sending — the patrol is saved paused (not activated) and that from-scratch run did not touch the live instance.
- Receiving photos/files needs an extra Custom API connector with template `/file/bot{token}` (`TG_FILE_CONNECTOR`); without it the local shim answers file downloads with a clear 501. Not yet verified against a live gateway.

- `--browser` adds ~955 MB (measured: venv 233M + Chromium 722M) and a few minutes to the deploy; headed mode needs Xvfb. The agent never solves captchas or enters passwords — it stops and asks you.

Built for Fly.io Hack-mas 2026. Base agent: [nanobot](https://github.com/HKUDS/nanobot) (MIT).
