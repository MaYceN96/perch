#!/usr/bin/env python3
"""Tests for perch_sendgate.py. The pure gate part runs anywhere; the wiring part needs the venv with
nanobot-ai and python-telegram-bot and drives updates through a real PTB Application (process_update),
so a "/send" that Telegram marks as a bot command takes the same path it takes in production.
No network: SMTP, Telegram replies and the gate's own notices are replaced."""
import asyncio, os, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.environ.get("PERCH_APP_DIR") or next(
    (p for p in (os.path.join(HERE, "..", "sprite"), os.path.join(HERE, ".."), "/home/sprite/app") if os.path.exists(os.path.join(p, "perch_sendgate.py"))),
    os.path.join(HERE, "..", "sprite"))
sys.path.insert(0, APP)
import perch_sendgate as sg

R = []
def ok(n, c): R.append((n, bool(c))); print(("PASS " if c else "FAIL ") + n)


class Notifier:
    """Stands in for the Telegram notice: records sends (with buttons) and edits."""
    def __init__(self):
        self.sent, self.edits, self.mid = [], [], 100
    def __call__(self, text, buttons=None):
        self.mid += 1; self.sent.append((self.mid, text, buttons)); return self.mid
    def edit(self, mid, text):
        self.edits.append((mid, text))


D = tempfile.mkdtemp()
t = [1000.0]
nt = Notifier()
SF = os.path.join(tempfile.mkdtemp(), "ws", "sendgate-status.md")
gate = sg.SendGate(nt, audit_dir=D, clock=lambda: t[0], status_file=SF)

# ---- pure gate ----
ok("parse /send", sg.parse_command("/send a1b2c3") == ("send", "a1b2c3"))
ok("parse /send without space", sg.parse_command("/senda1b2c3") == ("send", "a1b2c3"))
ok("parse /drop with bot suffix", sg.parse_command("/drop@perch_bot a1b2c3") == ("drop", "a1b2c3"))
for bad in ("send a1b2c3", "/send", "/send a1b2c3 please", "/send A1B2C3", "please /send a1b2c3", "/send a1b2c3d4"):
    ok("parse rejects " + repr(bad), sg.parse_command(bad) is None)
gid = gate.hold(object(), "x@example.com", "Hi", "body text", ["a.pdf"])
mid, text, buttons = nt.sent[-1]
ok("notice shows recipient, subject, body, attachment", all(x in text for x in ("x@example.com", "Hi", "body text", "a.pdf")))
ok("notice carries Send email / Don't send buttons bound to the id",
   buttons == [[("Send email", f"pg:send:{gid}"), ("Don't send", f"pg:drop:{gid}")]])
ok("notice text asks for no typed id", "/send" not in text)
ok("take once", gate.take(gid, "send")["to"] == "x@example.com")
try:
    gate.take(gid, "send"); ok("take twice refused", False)
except sg.GateError:
    ok("take twice refused", True)
gid2 = gate.hold(object(), "y@example.com", "S", "b", [])
mid2 = nt.sent[-1][0]
t[0] += sg.TTL_S + 1
gate.hold(object(), "later@example.com", "S", "b", [])
ok("expired draft's notice edited to Expired on next hold", any(m == mid2 and "Expired" in tx for m, tx in nt.edits))
try:
    gate.take(gid2, "send"); ok("expired draft refused", False)
except sg.GateError:
    ok("expired draft refused", True)
audit = open(os.path.join(D, os.listdir(D)[0]), encoding="utf-8").read()
ok("audit has held/approved/expired, never the body", all(e in audit for e in ('"held"', '"approved"', '"expired"')) and "body text" not in audit)
st = open(SF, encoding="utf-8").read()
ok("status file lists id / state / time", f"| {gid2} | EXPIRED |" in st and "| id | state | at |" in st)
ok("status file holds no recipient, subject or body",
   not any(x in st for x in ("@example.com", "body text", "Subject", "a.pdf")) and "| Hi |" not in st)
out = gate.drain()
ok("expiry queued once for the session", [r["id"] for r in out] == [gid2] and out[0]["state"] == "EXPIRED")
ok("drain is one-shot", gate.drain() == [])
gate.record(gid2, "EXPIRED")
ok("re-recording a terminal state does not re-announce it", gate.drain() == [])
g3 = sg.SendGate(Notifier(), audit_dir=D, clock=lambda: t[0], status_file=SF)
for i in range(12):
    g3.record(f"{i:06x}", "WAITING")
ok("status file keeps only the latest 10, newest first",
   len(g3.recent) == 10 and g3.recent[0]["id"] == "00000b" and open(SF).read().count("| WAITING |") == 10)
g4_t = [5000.0]; g4n = Notifier()
g4 = sg.SendGate(g4n, audit_dir=D, clock=lambda: g4_t[0], status_file=None)
gx = g4.hold(object(), "q@example.com", "s", "b", []); mx = g4n.sent[-1][0]
g4_t[0] += sg.TTL_S + 1
ok("sweeper expires on time without a new hold", [d["id"] for d in g4.sweep()] == [gx]
   and any(m == mx and "Expired" in tx for m, tx in g4n.edits) and g4.drain()[0]["state"] == "EXPIRED")
for i in range(sg.MAX_PENDING - len(gate.pending)):
    gate.hold(object(), f"z{i}@example.com", "s", "b", [])
try:
    gate.hold(object(), "over@example.com", "s", "b", []); ok("pending cap", False)
except sg.GateError:
    ok("pending cap", True)

# the fixed line the agent says after handing a mail to the gate is shown to the owner: English
import re as _re
_ag = os.path.join(APP, "AGENTS.md")
if os.path.exists(_ag):
    _m = _re.search(r'After handing it over, say only "([^"]+)"', open(_ag, encoding="utf-8").read())
    ok("AGENTS: post-gate reply is the English fixed line", bool(_m) and not _re.search(r"[\u3400-\u9fff]", _m.group(1))
       and "Send email" in _m.group(1))
else:
    print("SKIP AGENTS check (no AGENTS.md next to the code)")

# ---- wired into nanobot + a real PTB Application ----
try:
    from nanobot.channels.email.runtime import EmailChannel
    from nanobot.bus.delivery import DeliveryRejectedError
    from nanobot.bus.events import OutboundMessage
    from nanobot.bus.queue import MessageBus
    import telegram
    from telegram import Update, MessageEntity
    from telegram.ext import ApplicationBuilder, MessageHandler, filters
except Exception as exc:
    print(f"SKIP wiring tests ({type(exc).__name__}: {str(exc)[:60]})")
else:
    OWNER = 9000001
    STRANGER = 12345
    nt2 = Notifier()
    t2 = [2000.0]
    SF2 = os.path.join(tempfile.mkdtemp(), "sendgate-status.md")
    g2 = sg.SendGate(nt2, audit_dir=tempfile.mkdtemp(), clock=lambda: t2[0], status_file=SF2)
    sg.install(str(OWNER), "", gate=g2)
    smtp = []
    ch = EmailChannel({"enabled": True, "consentGranted": True, "imapHost": "i", "imapUsername": "me@example.com",
                       "imapPassword": "x", "smtpHost": "s", "smtpUsername": "me@example.com", "smtpPassword": "x",
                       "fromAddress": "me@example.com", "allowFrom": ["me@example.com"]}, MessageBus())
    BUS = ch.bus
    def notices():
        out = []
        while BUS.inbound_size:
            out.append(BUS.inbound.get_nowait())
        return out
    def leak_free(m):
        return not any(x in (m.content + repr(m.metadata)) for x in ("@example.com", "约饭", "明天见", "Subject", "subject:"))
    ch._smtp_send = lambda m: smtp.append(m)

    # Production shape: nanobot's own text handler excludes commands; record anything that reaches it.
    app = ApplicationBuilder().token("0:test").build()
    app._initialized = True  # skip initialize(): it would call getMe over the network
    reached_model = []
    async def nanobot_text(update, context): reached_model.append(update.effective_message.text)
    app.add_handler(MessageHandler((filters.TEXT) & ~filters.COMMAND, nanobot_text))

    replies, answers = [], []
    async def fake_reply_text(self, text, *a, **k): replies.append(text)
    async def fake_answer(self, text=None, *a, **k): answers.append(text)
    telegram.Message.reply_text = fake_reply_text
    telegram.CallbackQuery.answer = fake_answer

    uid = [1]
    def text_update(text, user, chat=None, reply_to=False):
        uid[0] += 1
        chat = chat or user
        msg = {"message_id": uid[0], "date": 0, "text": text,
               "chat": {"id": chat, "type": "private" if chat == user else "supergroup"},
               "from": {"id": user, "is_bot": False, "first_name": "u"}}
        if text.startswith("/"):
            first = text.split()[0]
            msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(first)}]
        if reply_to:
            msg["reply_to_message"] = {"message_id": 1, "date": 0, "text": "held", "chat": msg["chat"],
                                       "from": {"id": 1, "is_bot": True, "first_name": "bot"}}
        return Update.de_json({"update_id": uid[0], "message": msg}, app.bot)
    def tap(data, user, chat=None):
        uid[0] += 1
        chat = chat or user
        return Update.de_json({"update_id": uid[0], "callback_query": {
            "id": str(uid[0]), "chat_instance": "c", "data": data,
            "from": {"id": user, "is_bot": False, "first_name": "u"},
            "message": {"message_id": 101, "date": 0, "text": "held",
                        "chat": {"id": chat, "type": "private" if chat == user else "supergroup"},
                        "from": {"id": 1, "is_bot": True, "first_name": "bot"}}}}, app.bot)

    async def hold(to="friend@example.com"):
        m = OutboundMessage(channel="email", chat_id=to, content="明天见", metadata={"subject": "约饭"})
        try:
            await ch.send(m)
        except DeliveryRejectedError as e:
            return str(e), nt2.sent[-1]
        return None, None

    async def flow():
        err, (mid, text, buttons) = await hold()
        ok("email send is held (DeliveryRejected), nothing to SMTP", "held as #" in err and smtp == [])
        gid = buttons[0][0][1].split(":")[2]
        ok("notice to owner shows the exact mail with buttons", "friend@example.com" in text and "约饭" in text and "明天见" in text)

        await app.process_update(text_update("hello", OWNER))
        ok("ordinary text still reaches nanobot", reached_model == ["hello"])

        await app.process_update(tap(f"pg:send:{gid}", STRANGER))
        ok("stranger's tap refused, nothing sent, told why", smtp == [] and gid in g2.pending and "Only the owner" in (answers[-1] or ""))
        await app.process_update(tap(f"pg:send:{gid}", OWNER, chat=-100777))
        ok("owner tap from a group chat refused", smtp == [] and gid in g2.pending)
        await app.process_update(tap("pg:send:000000", OWNER))
        ok("unknown id: answered, nothing sent", smtp == [] and "not found" in (answers[-1] or ""))

        await app.process_update(tap(f"pg:send:{gid}", OWNER))
        ok("owner tap Send email sends exactly that mail once", len(smtp) == 1 and smtp[0]["To"] == "friend@example.com"
           and smtp[0]["Subject"] == "约饭" and "明天见" in smtp[0].get_content())
        ok("notice rewritten to Sent and buttons removed", any(m == mid and "Sent" in tx for m, tx in nt2.edits))
        ok("tap toast says sent", "Sent to" in (answers[-1] or ""))
        n = notices()
        ok("SENT told to the owner's existing TG session once, via channel=system",
           len(n) == 1 and n[0].channel == "system" and n[0].chat_id == f"telegram:{OWNER}"
           and n[0].session_key == f"telegram:{OWNER}" and n[0].require_existing_session
           and not n[0].is_user_input and n[0].metadata.get("sendgate_state") == "SENT"
           and f"#{gid}: SENT at " in n[0].content)
        ok("SENT notice carries no recipient, subject or body", leak_free(n[0]))
        await app.process_update(tap(f"pg:send:{gid}", OWNER))
        await app.process_update(text_update(f"/send {gid}", OWNER))
        ok("double tap and a later /send text do nothing more", len(smtp) == 1)
        ok("one-shot: no second session notice for the same mail", notices() == [])
        ok("gate taps/commands never reach the model", reached_model == ["hello"])

        err, (mid_b, _, b_buttons) = await hold("b@example.com")
        gid_b = b_buttons[0][1][1].split(":")[2]
        await app.process_update(tap(f"pg:drop:{gid_b}", OWNER))
        ok("Don't send discards and notice shows Cancelled", len(smtp) == 1 and gid_b not in g2.pending
           and any(m == mid_b and "Cancelled" in tx for m, tx in nt2.edits))
        n = notices()
        ok("CANCELLED told once, leak-free", len(n) == 1 and n[0].metadata["sendgate_state"] == "CANCELLED" and leak_free(n[0]))

        # text fallback through PTB with the bot_command entity Telegram adds (the path that was lost before)
        _, (_, _, c_buttons) = await hold("c@example.com")
        gid_c = c_buttons[0][0][1].split(":")[2]
        await app.process_update(text_update(f"/send {gid_c}", STRANGER))
        ok("stranger /send text refused with a reply", len(smtp) == 1 and gid_c in g2.pending and "Only the owner" in replies[-1])
        await app.process_update(text_update(f"/send{gid_c}", OWNER, reply_to=True))
        ok("owner /send text (no space, as a quoted reply) reaches the gate and sends", len(smtp) == 2 and smtp[1]["To"] == "c@example.com")
        await app.process_update(text_update("/send", OWNER))
        ok("bare /send gets a hint, not silence", "buttons" in replies[-1])
        _, (_, _, d_buttons) = await hold("d@example.com")
        gid_d = d_buttons[0][0][1].split(":")[2]
        await asyncio.gather(app.process_update(tap(f"pg:send:{gid_d}", OWNER)),
                             app.process_update(text_update(f"/send {gid_d}", OWNER)))
        ok("concurrent tap + /send send once", len(smtp) == 3)
        n = [m for m in notices() if m.metadata["sendgate_state"] == "SENT"]
        ok("concurrent tap + /send: one SENT notice per mail (c and d)", sorted(m.metadata["sendgate_id"] for m in n) == sorted([gid_c, gid_d]))

        # FAILED: SMTP raises on approval
        _, (_, _, f_buttons) = await hold("f@example.com")
        gid_f = f_buttons[0][0][1].split(":")[2]
        def boom(m): raise ConnectionRefusedError("smtp down")
        ch._smtp_send = boom
        await app.process_update(tap(f"pg:send:{gid_f}", OWNER))
        ch._smtp_send = lambda m: smtp.append(m)
        n = notices()
        ok("FAILED told once, leak-free, nothing sent", len(smtp) == 3 and len(n) == 1
           and n[0].metadata["sendgate_state"] == "FAILED" and leak_free(n[0]) and "Nothing was sent" in n[0].content)

        # EXPIRED: sweeper path, then a late tap
        _, (mid_e, _, e_buttons) = await hold("e@example.com")
        gid_e = e_buttons[0][0][1].split(":")[2]
        t2[0] += sg.TTL_S + 1
        g2.sweep(); await g2.flush()
        n = notices()
        ok("EXPIRED told once by the sweeper, leak-free", len(n) == 1 and n[0].metadata["sendgate_state"] == "EXPIRED"
           and n[0].metadata["sendgate_id"] == gid_e and leak_free(n[0]))
        await app.process_update(tap(f"pg:send:{gid_e}", OWNER))
        ok("late tap on an expired mail sends nothing and tells nothing new", len(smtp) == 3 and notices() == [])

        st = open(SF2, encoding="utf-8").read()
        ok("status file shows all four end states", all(f"| {g} | {s_} |" in st for g, s_ in
           ((gid, "SENT"), (gid_b, "CANCELLED"), (gid_f, "FAILED"), (gid_e, "EXPIRED"))))
        ok("status file holds no recipient, subject or body", leak_free(type("M", (), {"content": st, "metadata": {}})()))
        ok("the system notice is routed by nanobot to the telegram session (not a new one)",
           n[0].session_key == f"telegram:{OWNER}" and n[0].chat_id.split(":", 1) == ["telegram", str(OWNER)])
        ok("still nothing gate-related reached the model", reached_model == ["hello"])
    asyncio.run(flow())

fails = [n for n, c in R if not c]
print(f"\n{len(R) - len(fails)}/{len(R)} PASS"); sys.exit(1 if fails else 0)
