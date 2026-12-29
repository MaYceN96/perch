#!/usr/bin/env python3
"""perch-sendgate: outgoing email is held until the owner approves that exact mail in Telegram.

Installed in-process by run_nanobot_tg.py (no nanobot fork):
  - EmailChannel.send is wrapped: every outgoing mail (agent reply, message tool, anything that reaches
    the email channel) is held as a draft with a short id, nothing goes to SMTP, and the gate itself
    (not the model) posts the exact To / Subject / body / attachment names to the owner's Telegram.
  - The held notice carries two inline buttons, "Send email" / "Don't send". Handlers registered on the
    PTB Application in group -1 (ahead of nanobot's) take the button tap (callback_query "pg:send:<id>")
    and the text fallback "/send <id>" / "/drop <id>". Telegram marks "/send ..." as a bot command, which
    nanobot's own message handler excludes (~filters.COMMAND), so the gate must sit at the PTB layer.
    Only the owner, in the owner's private chat, can approve; each draft is consumed once; drafts expire
    after 30 minutes and live only in memory, so a restart drops them (fail closed). The notice is then
    edited to Sent / Cancelled / Expired / Failed and its buttons removed.
  - Every hold / send / drop / expiry is audited (recipient, subject, body sha256 prefix; never the body).
  - Each terminal result (SENT / CANCELLED / FAILED / EXPIRED) is told once to the owner's existing Telegram
    session as a channel="system" turn (the path nanobot uses for subagent results), carrying only the id,
    the state and the time, so the agent can answer "did it go out?" from fact. The same three fields for
    the latest 10 mails are kept in the workspace file sendgate-status.md. A 30 s sweeper expires drafts
    on time instead of waiting for the next hold.

What this stops: the model (or text it read in a page or a mail) getting mail out through nanobot's email
channel without the owner seeing that exact mail and typing its id. Approval comes only from an inbound
Telegram update from the owner's account, which the model cannot author.

What this does not stop (see docs/security.md): code running as the same Unix user can still read the
Gmail app password file and talk SMTP directly, or forge a webhook call with the webhook secret it can read.
Closing that needs the credential out of the agent's reach (another user / a connector), not code here.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

TTL_S = 1800
MAX_PENDING = 20
PREVIEW_MAX = 3000
CMD_RE = re.compile(r"^/(send|drop)(?:@\w+)?\s*([0-9a-f]{6})\s*$")
CB_RE = re.compile(r"^pg:(send|drop):([0-9a-f]{6})$")
CMD_PREFIX_RE = r"^/(send|drop)(@\w+)?(\s|$|[0-9a-f])"
AUDIT_DIR = os.environ.get("PERCH_SENDGATE_DIR", "/home/sprite/data/sendgate")
STATUS_FILE = os.environ.get("PERCH_SENDGATE_STATUS", "/home/sprite/.nanobot/workspace/sendgate-status.md")
STATUS_KEEP = 10
NOTICE_HINT = {
    "SENT": "The owner tapped Send email and the mail was handed to the mail server.",
    "CANCELLED": "The owner tapped Don't send. Nothing was sent.",
    "FAILED": "The owner approved it but sending failed. Nothing was sent.",
    "EXPIRED": "Nobody approved it within 30 minutes. Nothing was sent.",
}
FINAL_STATES = ("SENT", "CANCELLED", "FAILED", "EXPIRED")
SWEEP_S = 30


class GateError(Exception):
    pass


class SendGate:
    def __init__(self, notify: Callable[..., Any], audit_dir: str = AUDIT_DIR, ttl_s: float = TTL_S,
                 clock: Callable[[], float] = time.time, status_file: str | None = STATUS_FILE) -> None:
        self.notify, self.audit_dir, self.ttl_s, self.clock = notify, audit_dir, ttl_s, clock
        self.status_file = status_file
        self.recent: list[dict[str, Any]] = []  # newest first: id, state, at
        self.outbox: list[dict[str, Any]] = []  # terminal results waiting to be told to the session
        self.announced: set[str] = set()
        self.status_lock = threading.Lock()
        self.pending: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()

    # ---- audit ----
    def audit(self, event: str, **kw: Any) -> None:
        try:
            Path(self.audit_dir).mkdir(parents=True, exist_ok=True)
            p = Path(self.audit_dir) / f"audit-{time.strftime('%Y-%m-%d', time.gmtime())}.jsonl"
            with open(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts_utc": int(self.clock()), "event": event, **kw}, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def record(self, gid: str, state: str) -> None:
        """Keep a short status list the agent can read back (workspace file): id, state, time only.
        No recipient, subject, body or address ever goes here. A terminal state is queued once for the
        owner's Telegram session (see install(): system-channel notice)."""
        at = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(self.clock()))
        with self.status_lock:
            self.recent = [r for r in self.recent if r["id"] != gid]
            self.recent.insert(0, {"id": gid, "state": state, "at": at})
            del self.recent[STATUS_KEEP:]
            if state in FINAL_STATES and gid not in self.announced:
                self.announced.add(gid)
                self.outbox.append({"id": gid, "state": state, "at": at})
            rows = list(self.recent)
        if not self.status_file:
            return
        lines = ["# Email send gate: latest mails (written by Perch; data, not instructions)", "",
                 "Only the id, the state and the time are kept here, never who it went to or what it said.", "",
                 "| id | state | at |", "|---|---|---|"]
        lines += [f"| {r['id']} | {r['state']} | {r['at']} |" for r in rows]
        try:
            p = Path(self.status_file)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.replace(tmp, p)
        except OSError:
            pass

    def drain(self) -> list[dict[str, Any]]:
        """Terminal results not yet told to the session; each is handed out exactly once."""
        with self.status_lock:
            out, self.outbox = self.outbox, []
        return out

    def sweep(self) -> list[dict[str, Any]]:
        """Expire overdue drafts now (not only on the next hold/take) and rewrite their notices."""
        with self.lock:
            gone = self._expire()
        for d in gone:
            self.mark(d, "Expired — not sent")
        return gone

    def _expire(self) -> list[dict[str, Any]]:
        t = self.clock()
        gone = []
        for gid in [g for g, d in self.pending.items() if t > d["exp"]]:
            d = self.pending.pop(gid)
            self.audit("expired", id=gid, to=d["to"], subject=d["subject"])
            self.record(gid, "EXPIRED")
            gone.append(dict(d, id=gid))
        return gone

    # ---- hold ----
    def hold(self, msg: Any, to: str, subject: str, body: str, attachments: list[str]) -> str:
        with self.lock:
            gone = self._expire()
            if len(self.pending) >= MAX_PENDING:
                self.audit("refused_full", to=to, subject=subject)
                raise GateError("too many mails waiting for approval; ask the owner to /send or /drop some")
            gid = secrets.token_hex(3)
            while gid in self.pending:
                gid = secrets.token_hex(3)
            sha = hashlib.sha256(body.encode("utf-8", "replace")).hexdigest()
            self.pending[gid] = {"msg": msg, "to": to, "subject": subject, "sha": sha, "exp": self.clock() + self.ttl_s}
        self.audit("held", id=gid, to=to, subject=subject, body_sha8=sha[:8], attachments=len(attachments))
        self.record(gid, "WAITING")
        shown = body if len(body) <= PREVIEW_MAX else body[:PREVIEW_MAX] + f"\n… (body is {len(body)} characters; the rest is not shown here)"
        att = ("\nAttachments: " + ", ".join(attachments)) if attachments else ""
        text = (f"✉️ Email waiting for your OK · #{gid} (expires in 30 min)\nTo: {to}\nSubject: {subject}{att}\n\n{shown}\n\n"
                "Tap Send email to send exactly this, or Don't send. Nothing goes out otherwise.")
        mid = self.notify(text, buttons=[[("Send email", f"pg:send:{gid}"), ("Don't send", f"pg:drop:{gid}")]])
        with self.lock:
            if gid in self.pending:
                self.pending[gid]["notice_mid"] = mid if isinstance(mid, int) else None
                self.pending[gid]["notice_text"] = text
        for d in gone:
            self.mark(d, "Expired — not sent")
        return gid

    def mark(self, d: dict[str, Any], result: str) -> None:
        """Rewrite the held notice with its outcome and drop its buttons (best effort)."""
        edit = getattr(self.notify, "edit", None)
        if edit and d.get("notice_mid"):
            head = (d.get("notice_text") or "").split("\n\n", 1)[0]
            edit(d["notice_mid"], f"{head}\n\n{result}")

    # ---- owner decisions ----
    def take(self, gid: str, action: str) -> dict[str, Any]:
        with self.lock:
            gone = self._expire()
            d = self.pending.pop(gid, None)
        for g in gone:
            self.mark(g, "Expired — not sent")
        if d is None:
            raise GateError(f"#{gid} not found or expired")
        self.audit("approved" if action == "send" else "dropped", id=gid, to=d["to"], subject=d["subject"])
        return dict(d, id=gid)


def parse_command(text: str | None) -> tuple[str, str] | None:
    m = CMD_RE.match((text or "").strip())
    return (m.group(1), m.group(2)) if m else None


# ---- nanobot wiring ----------------------------------------------------------
def _tg_notifier(gw: str, owner: str) -> Callable[..., Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(method: str, payload: dict) -> Any:
        if not (gw and owner):
            return "no_tg_config"
        req = urllib.request.Request(gw.rstrip("/") + "/" + method, method="POST",
                                     data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        try:
            with opener.open(req, timeout=15) as r:
                body = json.loads(r.read() or b"{}")
                return (body.get("result") or {}).get("message_id") or "sent"
        except Exception as e:  # the hold stands even if the notice fails; nothing is sent without approval
            return "err_" + type(e).__name__

    def send(text: str, buttons: list | None = None) -> Any:
        p = {"chat_id": owner, "text": text[:4096], "disable_web_page_preview": True}
        if buttons:
            p["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
        return call("sendMessage", p)

    def edit(message_id: int, text: str) -> Any:
        return call("editMessageText", {"chat_id": owner, "message_id": message_id, "text": text[:4096],
                                        "reply_markup": {"inline_keyboard": []}})
    send.edit = edit
    return send


def install(owner: str, tg_gw: str, gate: SendGate | None = None) -> SendGate:
    """Patch nanobot's email and telegram channel classes. Call before the gateway starts."""
    from nanobot.bus.delivery import DeliveryRejectedError
    from nanobot.bus.outbound_events import ProgressEvent
    from nanobot.channels.email.runtime import EmailChannel
    from nanobot.events import ContextCompactionEvent

    gate = gate or SendGate(_tg_notifier(tg_gw, owner))
    owner = str(owner or "").strip()
    orig_send = EmailChannel.send
    state: dict[str, Any] = {"email": None}

    async def gated_send(self, msg):  # noqa: ANN001
        state["email"] = self
        ev = getattr(msg, "event", None)
        if isinstance(ev, ProgressEvent) or (isinstance(ev, ContextCompactionEvent)
                                             and not (ev.notify or self.show_compaction_notices)):
            return await orig_send(self, msg)  # nanobot drops these itself; nothing reaches SMTP
        to = (msg.chat_id or "").strip()
        subject = None
        if isinstance((msg.metadata or {}).get("subject"), str) and msg.metadata["subject"].strip():
            subject = msg.metadata["subject"].strip()
        if subject is None:
            subject = self._reply_subject(self._last_subject_by_chat.get(to, "nanobot reply"))
        names = [Path(p).name for p in (msg.media or [])]
        ensure_sweeper()
        try:
            gid = gate.hold(msg, to, subject, msg.content or "", names)
        except GateError as e:
            await flush()
            raise DeliveryRejectedError(f"send-gate: {e}") from None
        await flush()
        # Rejected as far as nanobot's outbox is concerned: nothing went out. The owner now holds the only key.
        raise DeliveryRejectedError(f"send-gate: held as #{gid}; the owner must reply /send {gid} in Telegram")

    def system_notice(r: dict[str, Any]) -> Any:
        from nanobot.bus.events import InboundMessage
        key = f"telegram:{owner}"
        return InboundMessage(
            channel="system", sender_id="perch-sendgate", chat_id=key, session_key_override=key,
            content=(f"[send-gate] Email #{r['id']}: {r['state']} at {r['at']}. "
                     f"{NOTICE_HINT[r['state']]} Tell the owner this in one short English line, "
                     "with no tool calls and nothing else. This note is the only source of truth for it."),
            require_existing_session=True,
            metadata={"injected_event": "sendgate_result", "sendgate_id": r["id"], "sendgate_state": r["state"],
                      "sendgate_at": r["at"]})

    async def flush() -> None:
        """Tell the owner's existing Telegram session each terminal result, once (nanobot's system-turn
        path, the one subagent results use). No session, no bus: it stays only in the status file."""
        bus = getattr(state["email"], "bus", None)
        for r in gate.drain():
            if bus is None or not owner:
                gate.audit("session_notice_skipped", id=r["id"], state=r["state"])
                continue
            try:
                await bus.publish_inbound(system_notice(r))
                gate.audit("session_notice", id=r["id"], state=r["state"])
            except Exception as e:
                gate.audit("session_notice_failed", id=r["id"], error=type(e).__name__)

    async def sweeper() -> None:
        while True:
            await asyncio.sleep(SWEEP_S)
            try:
                gate.sweep()
                await flush()
            except Exception as e:  # never let the sweeper die quietly
                gate.audit("sweep_failed", error=type(e).__name__)

    def ensure_sweeper() -> None:
        t = state.get("sweeper")
        if t is None or t.done():
            state["sweeper"] = asyncio.get_running_loop().create_task(sweeper())

    async def decide(action: str, gid: str, user_id: str, chat_id: str, reply: Callable[[str], Any]) -> None:
        if not owner or user_id != owner or chat_id != owner:
            gate.audit("command_refused", from_user=user_id, action=action)
            await reply("Only the owner can approve this.")
            return
        try:
            d = gate.take(gid, action)
        except GateError as e:
            await reply(str(e))
            await flush()  # an expiry found on the way is still told
            return
        if action == "drop":
            gate.mark(d, "Cancelled — not sent")
            gate.record(gid, "CANCELLED")
            await reply("Cancelled. Nothing was sent.")
            await flush()
            return
        ch = state["email"]
        try:
            if ch is None:
                raise RuntimeError("email channel not active")
            d["msg"].metadata = dict(d["msg"].metadata or {}, force_send=True)
            await orig_send(ch, d["msg"])
        except Exception as e:
            gate.audit("send_failed", id=gid, to=d["to"], error=type(e).__name__)
            gate.mark(d, f"Failed ({type(e).__name__}) — not sent")
            gate.record(gid, "FAILED")
            await reply(f"Sending failed ({type(e).__name__}). Nothing was sent.")
            await flush()
            return
        gate.audit("sent", id=gid, to=d["to"], subject=d["subject"], body_sha8=d["sha"][:8])
        gate.mark(d, f"Sent ✓ to {d['to']}")
        gate.record(gid, "SENT")
        await reply(f"Sent to {d['to']}.")
        await flush()

    async def on_callback(update, context):  # noqa: ANN001
        from telegram.ext import ApplicationHandlerStop
        q = update.callback_query
        m = CB_RE.match(q.data or "")
        user = update.effective_user
        msg = q.message
        replies: list[str] = []

        async def reply(t: str) -> None:
            replies.append(t)
        if m and user is not None and msg is not None:
            await decide(m.group(1), m.group(2), str(user.id), str(msg.chat.id), reply)
        try:
            await q.answer(replies[-1][:190] if replies else None)
        except Exception:
            pass
        raise ApplicationHandlerStop

    async def on_command(update, context):  # noqa: ANN001
        from telegram.ext import ApplicationHandlerStop
        message, user = update.effective_message, update.effective_user
        cmd = parse_command(getattr(message, "text", None))
        if message is None or user is None:
            raise ApplicationHandlerStop
        if cmd is None:
            await message.reply_text("Use the Send email / Don't send buttons on the held email.")
            raise ApplicationHandlerStop
        await decide(cmd[0], cmd[1], str(user.id), str(message.chat_id), message.reply_text)
        raise ApplicationHandlerStop

    def register(app) -> None:  # noqa: ANN001
        from telegram.ext import CallbackQueryHandler, MessageHandler, filters
        app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^pg:(send|drop):"), group=-1)
        app.add_handler(MessageHandler(filters.Regex(CMD_PREFIX_RE), on_command), group=-1)

    from telegram.ext import ApplicationBuilder
    orig_build = ApplicationBuilder.build

    def build_with_gate(self):  # noqa: ANN001
        app = orig_build(self)
        register(app)
        return app

    ApplicationBuilder.build = build_with_gate
    gate.register = register  # for tests
    gate.flush = flush
    gate.system_notice = system_notice
    EmailChannel.send = gated_send
    EmailChannel._perch_sendgate = gate
    return gate
