# Perch — a personal agent that lives on a Fly Sprite

[![repo](https://img.shields.io/badge/github-MaYceN96%2Fperch-black?logo=github)](https://github.com/MaYceN96/perch) [![license](https://img.shields.io/badge/license-MIT-blue)](LICENSE) ![runs on](https://img.shields.io/badge/runs%20on-Fly%20Sprites%202-8b5cf6)

**EN** · Perch is a Telegram-first personal agent that runs on your own [Fly.io Sprite](https://docs.fly.io/sprites/). It sleeps when idle, wakes in ~2 s when you message it, reaches Telegram and your model only through **Sprites connectors** (no API keys inside the Sprite), and gives your other agents a signed one-line **push** channel straight to your phone.

**中文** · Perch 是一个以 Telegram 为入口、跑在你自己 Fly Sprite 上的私人 agent。空闲即睡、来消息约 2 秒唤醒；Telegram 与模型都只经 **Sprites connector** 访问（Sprite 里不放任何 key）；还给你的其他 agent 一条签名的一行式 **push** 通道，直达你手机。

**EN** · Most personal-agent demos stop at a chatbot that answers. Perch is the resident layer *underneath* the chat: persistent long-term memory, a task board and relationship graph, a 270k-token context window with compression, browser and email tools, and a signed push channel that lets every other agent you run report into the same Telegram thread — and be reasoned over there, not just pinged. If an owner-operated personal agent needs it — remembering who is doing what, staying silent on progress and speaking up on blockers, asking before it sends mail, hearing from other agents without a shared secret, and keeping every API key out of the Sprite — it is in here, working, and spelled out below.

**中文** · 大多数个人 agent 的演示止于一个会回复的聊天机器人。Perch 是聊天框下面的常驻层：长期记忆、任务板与关系图、27 万上下文与压缩、浏览器与邮箱工具，外加一条签名 push 通道，让你跑的其他 agent 都能汇报进同一个 Telegram 线程——而且是在会话里被推理处理，不只是响一声。一个归自己运营的个人 agent 需要的东西——记住谁在做什么、进度不打扰但卡点要出声、发信前先问你、跨 agent 汇报不共享密钥、所有 API key 都不进 Sprite——这里都有，在跑通，且下面逐项写清。

![Perch demo: hello on Telegram → reply → enroll an agent → signed push → it lands in Telegram](docs/demo.gif)

*Illustrated flow (composited frames, not a screen recording). The same flows — chat, enroll, signed push into the main session — have since run live on Telegram; see §10 for exactly what was verified and what remains a stated limit.*

🍿 **Live demo, 2:36, real recording: [watch Perch run end to end](https://drive.google.com/file/d/144K0c0BImpLjWRAtdZpj6KyfbP6SQLFJ/view?usp=drivesdk)** · 实录：聊天往返、闸门发信、浏览器截图、push 登记→确认→进会话、读信搜索、记忆段——每段证明什么见 §10。

## 1. What you get / 你会得到
- Telegram bot only you can talk to (owner ID allow-list) · 只认你一个人的 TG bot
- Memory compression & single-thread context tuning: a 270k-token context window by default (`CONTEXT_WINDOW=270000` in the `deploy.sh` defaults, substituted into the `__CTX__` placeholder in `sprite/nanobot.config.template.json` at deploy time), with resident long-term memory items mirrored into MEMORY.md, which nanobot loads into every conversation · 默认 27 万上下文（deploy.sh 默认值 `CONTEXT_WINDOW=270000`，部署时替换进模板的 `__CTX__`），常驻长期记忆镜像进 MEMORY.md、每轮对话都会读入
  - Note: the 15 idle minutes full-summary behavior is not configured in this repo's template files; it relies on the base nanobot runtime if enabled there. · 注：空闲 15 分钟全量摘要不在本仓模板里配置，取决于底层 nanobot 运行时是否开启
- Resident record, not chat amnesia: the same on-Sprite store holds long-term memory items, a task board (open · doing · blocked · done · dropped, every change logged) and a relationship graph (people, projects, orgs, places and how they connect). Open tasks are mirrored into MEMORY.md, so in any conversation Perch can answer "who owns what, what is stuck" — task subjects and memory subjects name the same graph entities, so one call joins edges, open tasks and memories · 不是聊完就忘：同一存储里放长期记忆、任务板（每步变更留痕）与关系图（人、项目、组织、地点及连接），未完任务镜像进 MEMORY.md，任意会话里都能回答「谁负责什么、卡在哪」，任务与记忆共用同一实体名、一次查全
- Push, the headline: any other agent — on any machine, with no shared inbox or secret — can `perch-push question T-12 "need a decision"` and it lands not merely in your Telegram but inside Perch's main session, where Perch reasons over it and turns it into tasks. Enroll once with a public key, confirm from Telegram, revoke by name any time (§6) · 主打的 push：其他 agent 在任何机器上、无共享信箱也无共享密钥，一行命令推送进来——落点不只是你的 Telegram，而是 Perch 主会话内部，由 Perch 读懂并转成任务；公钥登记一次、TG 确认、随时按名吊销（§6）
- Browser (`--browser`): Perch opens real pages, reads them, acts on elements by stable identity, and returns a screenshot receipt to Telegram — with local/private addresses refused (§10) · 浏览器：打开真实页面、读内容、按稳定元素身份操作，把截图回执发回 TG，本地/私有地址拒访
- Optional email both ways, safely: read-only list / search / read that never marks mail read, and sending behind a gate — a mail leaves only after you tap Send email on the exact drafted mail in Telegram · 可选邮箱双向但安全：只读地列/搜/读（不标已读），发信有闸门——你在 TG 里对那封草稿原文点 Send email 才会发出
- Optional patrol: a scheduled sweep of the task board (overdue · due today · blocked · stale) that sends at most one short Telegram message per set per day — saved **paused** at deploy, code and tests ready, enabled only by the owner's own nod (§10) · 可选巡查：定时扫任务板四类条目、每组每天至多一条短消息；部署时保存为暂停，代码与测试已备，由主人点头才启用（§10）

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

Three scenes push was built for — the same enrol → confirm → signed-push → in-session flow ran live in the demo (§10):

1. **A coding agent on another box hits a real decision.** It pushes `blocked T-12 "headed browser, or stay headless?"`; you answer in Telegram; Perch receives it in its main session, reasons over it and updates the task board. No shared VPS, no shared inbox — the coding agent needs only its own keypair and this instance's public push endpoint. · 另一台机器上的编程 agent 卡在需要你拍板的点：推 `blocked`，你在 TG 回答，Perch 在主会话里接住、推理、更新任务板。不需要共享服务器或信箱，编程 agent 只需要自己的密钥对和本实例的公开 push 端点。
2. **An overnight research or ops agent reports in.** `progress` and `done` are stored silently instead of buzzing you; `question` breaks through. In the morning you ask Perch "what did everyone move?" and it answers from what landed in-session and what it filed as tasks — a record you can interrogate, not a pile of notifications. · 夜间调研/运维 agent 汇报：进度与完成静默存档、不打扰你，需要拍板时才出声；早上问 Perch「大家推进了什么」，它凭会话内落盘内容和任务板回答——是可追问的记录，不是一堆通知。
3. **A production watcher on a third host stays accountable but revocable.** Routine `fyi` (backup done) stays quiet; `blocked` (disk full) reaches you once. If that watcher is retired or compromised, `/revoke <name>` cuts exactly that agent, immediately, with no shared secret to rotate and no other agent disturbed. · 第三台主机上的生产监控保持可问责又可吊销：例行 `fyi` 静默，卡住才报一次；要退役或被攻破时 `/revoke <name>` 立即只切这一个 agent，无共享密钥要轮换，也不影响其他 agent。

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

- Browser (v0.1.9, `--browser`): the MCP tool passed its contract tests (27/27, including the four pre-recording gate fixes and the scroll-clears-screenshot-binding fix) and a from-scratch `./deploy.sh --patrol --browser` run on a throwaway Sprite (exit 0; memory 14 + browser 11 tools registered; the agent called the browser tools directly and read a real Chinese page; a Chinese screenshot was visually reviewed). Later live check: in a real Telegram session Perch invoked the browser end to end and returned a screenshot receipt (a 404 page and a failed search were reported as-is, not dressed up as success).
- v0.1.10 hardening (browser SSRF guard on `open` and on every request the page makes, stable element identity and no duplicate snapshot refs, socket timeouts, tg-shim method allow-list / GET-POST only / per-instance placeholder token, push notice caps, patrol dry-run that leaves state alone, memory fixes): browser 71, memory 77, patrol 11, push + shim 38 tests pass, including real-Chromium cases; a from-scratch run on a throwaway Sprite opened a public page and was refused `127.0.0.1` and `sprite.internal`. Known limits: WebSocket connections bypass the guard, DNS answers are re-checked every 60 s rather than pinned. Live Telegram use followed on the upgraded live instance (browser, mail and push-to-session segments in the demo recording).
- Send gate (email): 24 tests against nanobot 0.5.1's real channel classes; a from-scratch `--email` run with a dummy password showed the gate on, no gate when email is off, refusal to start when the owner is unknown, and no sending from the CLI. Verified live on the button flow: the exact drafted mail was shown in Telegram, Send email was tapped, and the real message arrived in a real mailbox; the CLI path cannot bypass the gate. (The first live try showed that a typed `/send <id>` never reached the gate — Telegram marks it as a bot command, which nanobot's message handler skips; the gate now sits on the Telegram application itself and the tests drive real updates through it.)

- Mail reading (`--email`, perch_mail.py): 54 tests drive the real `imaplib` client against a local IMAP server that records every command — list / search (Gmail syntax and Chinese words) / read, HTML to text, attachments by name only, and proof that only EXAMINE and BODY.PEEK reads ever reach the server. Verified live in a real Telegram session: Perch listed the newest headers, opened messages without marking them read, and searched by keyword, including Chinese terms.
- Push-to-session bridge (perch_pushbridge.py, push v0.3.3): verified pushes are delivered into Perch's main Telegram session as channel="system" turns; in the demo video Perch receives the wawan2 push in-session, reasons over it, and creates tasks from it. 22 bridge tests on nanobot 0.5.1's real bus and `TelegramChannel.start`, and push + shim 45 (spool written only after verification, 0600, cap, switch-off, session-only mode).
- Memory, task board and graph (v0.1.8 onward): passed from-scratch runs on throwaway Sprites — memory persists across sessions and restarts, secret-looking values are refused, task and relation flows work across fresh sessions. The demo's memory segment uses pre-seeded, labelled demo data written ahead of the recording, and Perch itself identifies it as pre-seeded in-session: that segment proves recall and reasoning over stored relations, tasks and memories, not verification by long-term real use.
- Patrol: code and tests are ready and its dry-run reports overdue/blocked work without sending or writing state as if a real run happened. On the team instance the automation is saved paused and not enabled, so Perch does not yet patrol-and-message on a schedule there; enabling it (`deploy.sh --patrol`) is the owner's call after their own test run. Deliberate boundary, not a missing feature.

## 11. Known limits / 已知限制
- Fly Free plan: 3 Sprites per org. Sprites run in `iad` only.
- Endpoint allow-lists need an org token (API only). Without it Perch still works.
- Public service hostnames include your org slug — don’t post them.
- v0.1.8 (memory layer + task board / relations graph + patrol, cumulative on v0.1.7) passed a from-scratch run on a throwaway Sprite (7/7 checks): memory persists across sessions and restarts, secret-looking values are refused, task and relation flows work across fresh sessions, and the patrol automation's dry-run reports overdue/blocked work without sending — the patrol is saved paused (not activated) and that from-scratch run did not touch the live instance. The live demo's memory segment is pre-seeded and labelled as such in-session; it is evidence of recall over stored data, not of long-term use.
- Receiving photos/files needs an extra Custom API connector with template `/file/bot{token}` (`TG_FILE_CONNECTOR`); without it the local shim answers file downloads with a clear 501. Not yet verified against a live gateway.

- `--browser` adds ~955 MB (measured: venv 233M + Chromium 722M) and a few minutes to the deploy; headed mode needs Xvfb. The agent never solves captchas or enters passwords — it stops and asks you.

Built for Fly.io Hack-mas 2026. Base agent: [nanobot](https://github.com/HKUDS/nanobot) (MIT).
