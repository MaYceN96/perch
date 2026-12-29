#!/usr/bin/env python3
"""Tests for perch_sendgate.py against nanobot's real EmailChannel / TelegramChannel classes (no network:
SMTP and Telegram are replaced). Needs the venv with nanobot-ai installed; the pure gate part runs anywhere."""
import asyncio, os, sys, tempfile, types

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.environ.get("PERCH_APP_DIR") or next(
    (p for p in (os.path.join(HERE, "..", "sprite"), os.path.join(HERE, ".."), "/home/sprite/app") if os.path.exists(os.path.join(p, "perch_sendgate.py"))),
    os.path.join(HERE, "..", "sprite"))
sys.path.insert(0, APP)
import perch_sendgate as sg

R = []
def ok(n, c): R.append((n, bool(c))); print(("PASS " if c else "FAIL ") + n)

D = tempfile.mkdtemp()
notes = []
t = [1000.0]
gate = sg.SendGate(notes.append, audit_dir=D, clock=lambda: t[0])

# ---- pure gate ----
ok("parse /send", sg.parse_command("/send a1b2c3") == ("send", "a1b2c3"))
ok("parse /drop with bot suffix", sg.parse_command("/drop@perch_bot a1b2c3") == ("drop", "a1b2c3"))
for bad in ("send a1b2c3", "/send", "/send a1b2c3 please", "/send A1B2C3", "please /send a1b2c3", "/send a1b2c3d4"):
    ok("parse rejects " + repr(bad), sg.parse_command(bad) is None)
gid = gate.hold(object(), "x@example.com", "Hi", "body text", ["a.pdf"])
ok("hold notifies owner with id, recipient, subject, body, attachment", notes and f"/send {gid}" in notes[-1]
   and "x@example.com" in notes[-1] and "Hi" in notes[-1] and "body text" in notes[-1] and "a.pdf" in notes[-1])
ok("take once", gate.take(gid, "send")["to"] == "x@example.com")
try:
    gate.take(gid, "send"); ok("take twice refused", False)
except sg.GateError:
    ok("take twice refused", True)
gid2 = gate.hold(object(), "y@example.com", "S", "b", [])
t[0] += sg.TTL_S + 1
try:
    gate.take(gid2, "send"); ok("expired draft refused", False)
except sg.GateError:
    ok("expired draft refused", True)
audit = open(os.path.join(D, os.listdir(D)[0]), encoding="utf-8").read()
ok("audit has held/approved/expired, never the body", all(e in audit for e in ('"held"', '"approved"', '"expired"')) and "body text" not in audit)
for i in range(sg.MAX_PENDING):
    gate.hold(object(), f"z{i}@example.com", "s", "b", [])
try:
    gate.hold(object(), "over@example.com", "s", "b", []); ok("pending cap", False)
except sg.GateError:
    ok("pending cap", True)

# ---- wired into nanobot ----
try:
    from nanobot.channels.email.runtime import EmailChannel
    from nanobot.channels.telegram.runtime import TelegramChannel
    from nanobot.bus.delivery import DeliveryRejectedError
    from nanobot.bus.events import OutboundMessage
    from nanobot.bus.queue import MessageBus
except Exception as exc:
    print(f"SKIP nanobot wiring tests ({type(exc).__name__}: {str(exc)[:60]})")
else:
    OWNER = "9000001"
    notes2 = []
    g2 = sg.SendGate(notes2.append, audit_dir=tempfile.mkdtemp())
    sg.install(OWNER, "", gate=g2)
    smtp = []
    ch = EmailChannel({"enabled": True, "consentGranted": True, "imapHost": "i", "imapUsername": "me@example.com",
                       "imapPassword": "x", "smtpHost": "s", "smtpUsername": "me@example.com", "smtpPassword": "x",
                       "fromAddress": "me@example.com", "allowFrom": ["me@example.com"]}, MessageBus())
    ch._smtp_send = lambda m: smtp.append(m)

    async def flow():
        m = OutboundMessage(channel="email", chat_id="friend@example.com", content="明天见", metadata={"subject": "约饭"})
        try:
            await ch.send(m); ok("email send is held (raises DeliveryRejected)", False)
        except DeliveryRejectedError as e:
            ok("email send is held (raises DeliveryRejected)", "held as #" in str(e))
        ok("nothing reached SMTP on hold", smtp == [])
        gid = notes2[-1].split("#", 1)[1][:6]
        ok("owner notice shows exact mail", "friend@example.com" in notes2[-1] and "约饭" in notes2[-1] and "明天见" in notes2[-1])

        replies = []
        class Msg:
            def __init__(self, text, chat_id): self.text, self.chat_id = text, chat_id
            async def reply_text(self, t): replies.append(t)
        def upd(text, uid, chat=None):
            return types.SimpleNamespace(message=Msg(text, int(chat or uid)), effective_user=types.SimpleNamespace(id=int(uid)))
        tg = TelegramChannel.__new__(TelegramChannel)
        await TelegramChannel._process_message_update(tg, upd(f"/send {gid}", "12345"))
        ok("command from a stranger is ignored, mail stays held", smtp == [] and gid in g2.pending)
        await TelegramChannel._process_message_update(tg, upd(f"/send {gid}", OWNER, chat="-100777"))
        ok("owner command from a group chat is ignored", smtp == [] and gid in g2.pending)
        await TelegramChannel._process_message_update(tg, upd("/send 000000", OWNER))
        ok("unknown id answered, nothing sent", smtp == [] and "不存在" in replies[-1])
        await TelegramChannel._process_message_update(tg, upd(f"/send {gid}", OWNER))
        ok("owner /send sends exactly that mail once", len(smtp) == 1 and smtp[0]["To"] == "friend@example.com"
           and smtp[0]["Subject"] == "约饭" and "明天见" in smtp[0].get_content())
        ok("owner told it went out", "已发出" in replies[-1])
        await TelegramChannel._process_message_update(tg, upd(f"/send {gid}", OWNER))
        ok("second /send of same id does nothing", len(smtp) == 1)
        m2 = OutboundMessage(channel="email", chat_id="b@example.com", content="x")
        try:
            await ch.send(m2)
        except DeliveryRejectedError:
            pass
        gid_b = notes2[-1].split("#", 1)[1][:6]
        await TelegramChannel._process_message_update(tg, upd(f"/drop {gid_b}", OWNER))
        ok("owner /drop discards", len(smtp) == 1 and gid_b not in g2.pending and "作废" in replies[-1])
    asyncio.run(flow())

fails = [n for n, c in R if not c]
print(f"\n{len(R) - len(fails)}/{len(R)} PASS"); sys.exit(1 if fails else 0)
