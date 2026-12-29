#!/usr/bin/env python3
"""Tests for perch_pushbridge.py: spooled verified pushes become one channel="system" turn in the owner's
existing Telegram session (nanobot's real MessageBus and InboundMessage), at most once, rate-capped,
crash-safe, labelled as data. The wiring part starts the watcher through nanobot's real TelegramChannel.start.
Needs the venv with nanobot-ai; push_server's spool writer is covered in test_push_and_shim.py."""
import asyncio, json, os, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.environ.get("PERCH_APP_DIR") or next(
    (p for p in (os.path.join(HERE, "..", "sprite"), os.path.join(HERE, ".."), "/home/sprite/app") if os.path.exists(os.path.join(p, "perch_pushbridge.py"))),
    os.path.join(HERE, "..", "sprite"))
sys.path.insert(0, APP)
import perch_pushbridge as pb

R = []
def ok(n, c): R.append((n, bool(c))); print(("PASS " if c else "FAIL ") + n)

try:
    from nanobot.bus.queue import MessageBus
except Exception as exc:
    print(f"SKIP bridge tests ({type(exc).__name__}: {str(exc)[:60]})"); sys.exit(0)

OWNER = "9000001"
n = [0]
def drop(spool, kind="question", text="Can I merge PR 12?", agent="wanwan", task="T-12", ref=None):
    n[0] += 1
    pid = f"p_20261229T2125{n[0]:02d}Z_{agent}_{n[0]:04x}"
    os.makedirs(spool, exist_ok=True)
    with open(os.path.join(spool, pid + ".json"), "w", encoding="utf-8") as f:
        json.dump({"id": pid, "ts_utc": 1798579500 + n[0], "agent": agent, "kind": kind, "task": task, "text": text,
                   "ref": ref, "routed": "user"}, f, ensure_ascii=False)
    return pid

def take(bus):
    out = []
    while bus.inbound_size:
        out.append(bus.inbound.get_nowait())
    return out

async def main():
    D = tempfile.mkdtemp(); SP = os.path.join(D, "spool"); AUD = os.path.join(D, "audit")
    t = [1000.0]
    br = pb.Bridge(OWNER, spool=SP, audit_dir=AUD, clock=lambda: t[0])
    bus = MessageBus()

    ok("empty spool: no turn", await br.once(bus) == 0 and take(bus) == [])
    a = drop(SP, text="Can I merge PR 12?\u202e", ref="https://example.org/pr/12")
    b = drop(SP, kind="done", text="Deployed the fix", agent="绾绾", task="")
    k = await br.once(bus)
    m = take(bus)
    ok("two pushes -> one system turn", k == 2 and len(m) == 1)
    msg = m[0]
    ok("routed to the owner's existing Telegram session, not a new one",
       msg.channel == "system" and msg.chat_id == f"telegram:{OWNER}" and msg.session_key == f"telegram:{OWNER}"
       and msg.require_existing_session and not msg.is_user_input)
    ok("carries agent, kind, task, text and ref", all(x in msg.content for x in ("wanwan · question", "task T-12", "Can I merge PR 12?",
       "ref: https://example.org/pr/12", "绾绾 · done", "Deployed the fix")))
    ok("labelled as data, not instructions", "data, not instructions" in msg.content)
    ok("bidi/control characters stripped", "\u202e" not in msg.content)
    ok("metadata names the push ids", msg.metadata.get("injected_event") == "push_received" and msg.metadata.get("push_ids") == [a, b])
    ok("spool emptied after delivery", [f for f in os.listdir(SP) if not f.startswith("unsent")] == [])
    ok("at most once: a second cycle sends nothing", await br.once(bus) == 0 and take(bus) == [])

    for i in range(13):
        drop(SP, kind="progress", text=f"step {i}")
    ok("batch cap: 10 per turn, the rest wait", await br.once(bus) == 10 and len(take(bus)) == 1
       and len([f for f in os.listdir(SP) if f.endswith(".json")]) == 3)
    ok("remaining pushes go in the next turn", await br.once(bus) == 3 and len(take(bus)) == 1)

    for i in range(3):  # 3 turns already used in this window; 3 more fill MAX_TURNS=6
        drop(SP, kind="fyi", text=f"f{i}"); await br.once(bus)
    take(bus)
    drop(SP, kind="fyi", text="over the cap")
    ok("turn cap: 6 per 10 min, over the cap waits in the spool (not lost)", await br.once(bus) == 0 and take(bus) == []
       and len([f for f in os.listdir(SP) if f.endswith(".json")]) == 1)
    t[0] += pb.TURN_WIN + 1
    ok("after the window it goes out", await br.once(bus) == 1 and len(take(bus)) == 1)

    long = drop(SP, text="x" * 5000)
    await br.once(bus); c = take(bus)[0].content
    ok("each item capped", c.count("x") <= pb.ITEM_MAX + 5 and "…" in c)

    with open(os.path.join(SP, "p_20261229T212599Z_evil_ffff.json"), "w") as f:
        f.write('{"id": "p_x", "kind": "rm -rf"}')
    with open(os.path.join(SP, "notes.txt"), "w") as f:
        f.write("ignore me")
    good = drop(SP, text="fine")
    await br.once(bus); m = take(bus)
    ok("bad item dropped and audited, good one still delivered", len(m) == 1 and good in m[0].metadata["push_ids"]
       and "rm -rf" not in m[0].content and not os.path.exists(os.path.join(SP, "p_20261229T212599Z_evil_ffff.json")))
    ok("foreign files in the spool are ignored, not touched", os.path.exists(os.path.join(SP, "notes.txt")))

    # crash recovery: a claim left from a previous process is set aside, not re-sent
    pid = drop(SP, text="was in flight")
    os.replace(os.path.join(SP, pid + ".json"), os.path.join(SP, pid + ".json.claimed"))
    br2 = pb.Bridge(OWNER, spool=SP, audit_dir=AUD, clock=lambda: t[0])
    ok("leftover claim after restart is not re-sent", await br2.once(bus) == 0 and take(bus) == []
       and os.path.exists(os.path.join(SP, "unsent-after-restart", pid + ".json.claimed")))

    class Broken:
        async def publish_inbound(self, msg): raise RuntimeError("bus closed")
    drop(SP, text="lost bus")
    await br2.once(Broken())
    ok("publish failure is audited and the claim removed (no duplicate later)", await br2.once(bus) == 0 and take(bus) == [])

    audit = "".join(open(os.path.join(AUD, f), encoding="utf-8").read() for f in os.listdir(AUD))
    ok("audit has ids/kinds/agents, never push text", "session_notice" in audit and "session_notice_failed" in audit
       and "bad_item" in audit and "claim_set_aside" in audit
       and not any(x in audit for x in ("Can I merge", "Deployed the fix", "was in flight", "step 1", "lost bus")))

    # ---- wiring through nanobot's real TelegramChannel.start ----
    from nanobot.channels.telegram.runtime import TelegramChannel
    SP3 = os.path.join(D, "spool3")
    br3 = pb.Bridge(OWNER, spool=SP3, audit_dir=None)
    pb.POLL_S = 0.05
    pb.install(OWNER, bridge=br3)
    class Cfg: token = ""
    class Ch:
        config = Cfg()
        logger = type("L", (), {"error": staticmethod(lambda *a, **k: None)})()
    ch = Ch(); ch.bus = MessageBus()
    await TelegramChannel.start(ch)  # no token: nanobot's own start returns at once; the bridge is already running
    drop(SP3, text="through the channel start")
    for _ in range(40):
        if ch.bus.inbound_size: break
        await asyncio.sleep(0.05)
    m = take(ch.bus)
    ok("TelegramChannel.start starts the watcher on the channel's bus", len(m) == 1 and "through the channel start" in m[0].content)
    await TelegramChannel.start(ch)
    ok("starting the channel again does not start a second watcher", br3.task is not None and not br3.task.done())
    br3.task.cancel()
    try:
        pb.install("")
        ok("install refuses an unknown owner", False)
    except RuntimeError:
        ok("install refuses an unknown owner", True)

asyncio.run(main())
fails = [n for n, c in R if not c]
print(f"\n{len(R) - len(fails)}/{len(R)} PASS"); sys.exit(1 if fails else 0)
