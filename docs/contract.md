# Tool-call contract (v0.1)

Scope: the four tool families Perch adds on top of nanobot: connectors, polling, messaging, and push. Goal: from the receipt alone the calling model knows its next move: retry, take another route, ask the user, or stop because the job is done.
Rule: an error code exists only if it changes what the caller does next.

Status: the receipt shape, error codes and the push endpoint are what the code follows. The `conn.*`, `poll.*`, `msg.*` and `push.inbox/ack` interfaces below are the agreed design; not all of them are implemented in this release.

## 1. Receipt
```json
{"ok": true, "tool": "msg.send", "result": {...}, "checks": [{"name":"delivered","status":"pass"}],
 "error": null, "retry": "no", "retry_after_s": null, "idem": "i_7f3c…",
 "trace_id": "t_20261227T010501Z_ab12", "contract_version": "0"}
```
- `ok` is true **only when verified**. Executed but not read back → `ok:false` with `timeout_unknown`, or a check with `unverified` and `retry:"unknown"`. Callers must never treat unverified as confirmed.
- `checks[].status` is one of `pass | fail | unverified`.
- `retry_after_s` is always present at top level; `null` when unused.
- `idem`: every write tool (`msg.send`, `msg.edit`, non-GET `conn.call`, `push.ack`) has one. If the caller omits it the tool generates it and writes it to the local archive before executing; the receipt always returns it. `msg.history` and `conn.lookup(idem)` look it up in the local archive only (no Telegram or gateway call), which is how `timeout_unknown` gets reconciled, even after context compaction.
- On error, `result` may carry known partial facts (e.g. `http_status`) in the same shape as on success.
- `retry`: `no` (don't), `safe` (repeat as-is with the same idem), `after` (wait `retry_after_s`), `unknown` (unclear whether it took effect; check first).
- `error`: `{"code","message","detail"}`, code from the table below.

## 2. Error codes (7)
| code | meaning | caller should | retry |
|---|---|---|---|
| invalid_args | bad arguments, nothing executed | fix arguments | no |
| denied | policy/permission refusal (connector 403, endpoint outside allow-list) | don't retry; tell the user if access is needed | no |
| not_found | target missing (chat, task, file) | change target or ask the user | no |
| rate_limited | throttled | wait `retry_after_s` | after |
| upstream_error | remote/gateway 5xx, definitely not applied | retry later | safe |
| timeout_unknown | timed out, may or may not have applied | verify with a read tool first | unknown |
| needs_user | needs a user action (authorize, scan, be present) | message the user and stop | no |

There is no generic `failed`; remote 4xx map onto the first four by meaning.

## 3. Interfaces
### Connectors
- `conn.list()` → always `ok:true`; each item `{name, status: connected|restricted|available, gateway_base_url?, setup_url?}`. Status is a result, not an error.
- `conn.call(name, method, path, body?, idem?)` → passed through the gateway; result carries `http_status` and `body`.
  - 403: if a `setup_url` exists and a user action can fix it → `needs_user` (with `setup_url`); allow-list or policy refusal the user can't fix → `denied`.
  - Endpoint allow-lists live on the connector (set via API).
  - **Redaction** before anything enters context or archive: recursively, any key whose name contains token/secret/key/password/authorization (case-insensitive) gets `[redacted]`; in values, `/bot<digits>:<string>` becomes `/bot[redacted]` and `Bearer <string>` becomes `Bearer [redacted]`.

### Polling
- `poll.add(name, every_s, target, cursor?)` registers a source (inbox, mailbox, RSS). It is woken by Sprite Automations, never by sleeping in-process.
- `poll.run(name)` → `{new: [...], next_cursor}`; read-only, does not advance. Each item carries a stable upstream `id` (file name, Message-ID).
- `poll.ack(name, next_cursor)` commits after processing (at-least-once). Committing the same or an older cursor is a no-op `ok`. A crash or suspend before ack means redelivery, never loss; callers dedupe by item `id`.
- `poll.remove(name)`.

### Messaging
- `msg.send(text, reply_to?, idem?)` sends only to the connected owner (chat ID is fixed in config, not a parameter); the receipt carries `message_id`, and the message is archived locally.
- `msg.edit(message_id, text, idem?)`: editing with the same text is naturally idempotent; on `timeout_unknown`, re-edit to reconcile.
- `msg.history(since?, limit)` reads the local archive only.
- Inbound messages are not a tool: webhook → archive → main chat.

### Push
- Inbound: `POST /push`, Ed25519-signed (see [security.md](security.md)).
- Tools: `push.inbox(since?)` reads recent pushes; `push.ack(id, note?)` marks one handled. Repeated ack is `ok`; unknown id → `not_found`.

## 4. Browser tools (same receipt)
Browser failures refine `detail.kind` instead of adding codes:
- `stale_ref` → `not_found`, `detail.next="resnapshot"`, `retry:"safe"` meaning *retry after a fresh snapshot* (a verbatim retry will fail).
- `no_match` → `not_found`; `wait_timeout` → `not_found`, `retry:"safe"`.
- action timeout → `timeout_unknown`, `retry:"unknown"` (snapshot to verify first).
- `site_blocked` → `denied`, `detail.next = headed | stop`; still blocked when headed → `needs_user`.
- The retry cap lives in the caller: **the same `detail.kind` twice in a row → stop and tell the user**.
- Screenshots return a local file path and dimensions, never inline image data.

## 5. Versioning
`contract_version` starts at `"0"` and increments on breaking changes. nanobot's built-in tools keep their own receipts.
