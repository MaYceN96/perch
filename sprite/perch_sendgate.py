#!/usr/bin/env python3
"""perch-sendgate: outgoing email is held until the owner approves that exact mail in Telegram.

Installed in-process by run_nanobot_tg.py (no nanobot fork):
  - EmailChannel.send is wrapped: every outgoing mail (agent reply, message tool, anything that reaches
    the email channel) is held as a draft with a short id, nothing goes to SMTP, and the gate itself
    (not the model) posts the exact To / Subject / body / attachment names to the owner's Telegram.
  - TelegramChannel._process_message_update is wrapped: a message from the owner's own private chat that is
    exactly "/send <id>" sends that held mail unchanged; "/drop <id>" discards it. Drafts expire after
    30 minutes and live only in memory, so a restart drops them (fail closed).
  - Every hold / send / drop / expiry is audited (recipient, subject, body sha256 prefix; never the body).

What this stops: the model (or text it read in a page or a mail) getting mail out through nanobot's email
channel without the owner seeing that exact mail and typing its id. Approval comes only from an inbound
Telegram update from the owner's account, which the model cannot author.

What this does not stop (see docs/security.md): code running as the same Unix user can still read the
Gmail app password file and talk SMTP directly, or forge a webhook call with the webhook secret it can read.
Closing that needs the credential out of the agent's reach (another user / a connector), not code here.
"""
from __future__ import annotations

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
CMD_RE = re.compile(r"^/(send|drop)(?:@\w+)?\s+([0-9a-f]{6})\s*$")
AUDIT_DIR = os.environ.get("PERCH_SENDGATE_DIR", "/home/sprite/data/sendgate")


class GateError(Exception):
    pass


class SendGate:
    def __init__(self, notify: Callable[[str], Any], audit_dir: str = AUDIT_DIR, ttl_s: float = TTL_S,
                 clock: Callable[[], float] = time.time) -> None:
        self.notify, self.audit_dir, self.ttl_s, self.clock = notify, audit_dir, ttl_s, clock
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

    def _expire(self) -> None:
        t = self.clock()
        for gid in [g for g, d in self.pending.items() if t > d["exp"]]:
            d = self.pending.pop(gid)
            self.audit("expired", id=gid, to=d["to"], subject=d["subject"])

    # ---- hold ----
    def hold(self, msg: Any, to: str, subject: str, body: str, attachments: list[str]) -> str:
        with self.lock:
            self._expire()
            if len(self.pending) >= MAX_PENDING:
                self.audit("refused_full", to=to, subject=subject)
                raise GateError("too many mails waiting for approval; ask the owner to /send or /drop some")
            gid = secrets.token_hex(3)
            while gid in self.pending:
                gid = secrets.token_hex(3)
            sha = hashlib.sha256(body.encode("utf-8", "replace")).hexdigest()
            self.pending[gid] = {"msg": msg, "to": to, "subject": subject, "sha": sha, "exp": self.clock() + self.ttl_s}
        self.audit("held", id=gid, to=to, subject=subject, body_sha8=sha[:8], attachments=len(attachments))
        shown = body if len(body) <= PREVIEW_MAX else body[:PREVIEW_MAX] + f"\n…（正文共 {len(body)} 字，后面未显示）"
        att = ("\n附件：" + "、".join(attachments)) if attachments else ""
        self.notify(f"✉️ 待发邮件 #{gid}（发信闸门，30 分钟内有效）\n收件人：{to}\n主题：{subject}{att}\n\n{shown}\n\n"
                    f"确认无误回 /send {gid} 发出；不发回 /drop {gid}。不回就不会发。")
        return gid

    # ---- owner decisions ----
    def take(self, gid: str, action: str) -> dict[str, Any]:
        with self.lock:
            self._expire()
            d = self.pending.pop(gid, None)
        if d is None:
            raise GateError(f"#{gid} 不存在或已过期")
        self.audit("approved" if action == "send" else "dropped", id=gid, to=d["to"], subject=d["subject"])
        return d


def parse_command(text: str | None) -> tuple[str, str] | None:
    m = CMD_RE.match((text or "").strip())
    return (m.group(1), m.group(2)) if m else None


# ---- nanobot wiring ----------------------------------------------------------
def _tg_notifier(gw: str, owner: str) -> Callable[[str], str]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def send(text: str) -> str:
        if not (gw and owner):
            return "no_tg_config"
        req = urllib.request.Request(gw.rstrip("/") + "/sendMessage", method="POST",
                                     data=json.dumps({"chat_id": owner, "text": text[:4096],
                                                      "disable_web_page_preview": True}).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with opener.open(req, timeout=15) as r:
                return "sent" if r.status == 200 else f"http_{r.status}"
        except Exception as e:  # the hold stands even if the notice fails; the owner just won't see an id
            return "err_" + type(e).__name__
    return send


def install(owner: str, tg_gw: str, gate: SendGate | None = None) -> SendGate:
    """Patch nanobot's email and telegram channel classes. Call before the gateway starts."""
    from nanobot.bus.delivery import DeliveryRejectedError
    from nanobot.bus.outbound_events import ProgressEvent
    from nanobot.channels.email.runtime import EmailChannel
    from nanobot.channels.telegram.runtime import TelegramChannel
    from nanobot.events import ContextCompactionEvent

    gate = gate or SendGate(_tg_notifier(tg_gw, owner))
    owner = str(owner or "").strip()
    orig_send = EmailChannel.send
    orig_process = TelegramChannel._process_message_update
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
        try:
            gid = gate.hold(msg, to, subject, msg.content or "", names)
        except GateError as e:
            raise DeliveryRejectedError(f"send-gate: {e}") from None
        # Rejected as far as nanobot's outbox is concerned: nothing went out. The owner now holds the only key.
        raise DeliveryRejectedError(f"send-gate: held as #{gid}; the owner must reply /send {gid} in Telegram")

    async def gated_process(self, update):  # noqa: ANN001
        message, user = getattr(update, "message", None), getattr(update, "effective_user", None)
        cmd = parse_command(getattr(message, "text", None)) if message is not None else None
        if cmd and user is not None:
            if not owner or str(user.id) != owner or str(message.chat_id) != owner:
                gate.audit("command_refused", from_user=str(getattr(user, "id", "")), action=cmd[0])
                return  # never forwarded to the model either
            action, gid = cmd
            try:
                d = gate.take(gid, action)
            except GateError as e:
                await message.reply_text(f"发信闸门：{e}")
                return
            if action == "drop":
                await message.reply_text(f"已作废 #{gid}，没有发出。")
                return
            ch = state["email"]
            try:
                if ch is None:
                    raise RuntimeError("email channel not active")
                d["msg"].metadata = dict(d["msg"].metadata or {}, force_send=True)
                await orig_send(ch, d["msg"])
            except Exception as e:
                gate.audit("send_failed", id=gid, to=d["to"], error=type(e).__name__)
                await message.reply_text(f"#{gid} 发送失败（{type(e).__name__}），没有发出。")
                return
            gate.audit("sent", id=gid, to=d["to"], subject=d["subject"], body_sha8=d["sha"][:8])
            await message.reply_text(f"已发出 #{gid} → {d['to']}")
            return
        return await orig_process(self, update)

    EmailChannel.send = gated_send
    TelegramChannel._process_message_update = gated_process
    EmailChannel._perch_sendgate = gate
    return gate
