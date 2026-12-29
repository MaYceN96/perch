"""Local tests for perch-patrol (no network: send() is replaced)."""
import datetime as dt, json, os, sys, tempfile
from zoneinfo import ZoneInfo
HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.environ.get("PERCH_APP_DIR") or next(
    (p for p in (os.path.join(HERE, "..", "sprite"), HERE, "/home/sprite/app") if os.path.exists(os.path.join(p, "perch_patrol.py"))),
    os.path.join(HERE, "..", "sprite"))
sys.path.insert(0, APP)
d = tempfile.mkdtemp()
os.environ["PERCH_PATROL_STATE"] = os.path.join(d, "patrol.json")
import perch_memory as pm, perch_patrol as pp
pp.STATE = os.environ["PERCH_PATROL_STATE"]
R = []
def ok(n, c): R.append((n, bool(c))); print(("PASS " if c else "FAIL ") + n)

sent = []
pp.send = lambda text: sent.append(text) or 200
s = pm.Store(os.path.join(d, "m.db"), "")
tz = ZoneInfo("Asia/Shanghai")
at = lambda y, m, dd, h=9: dt.datetime(y, m, dd, h, 0, tzinfo=tz)

ok("empty board: nothing", pp.run(at(2026, 12, 29), store=s)["result"] == "nothing" and not sent)
a = s.task_add("吊销 org token", due="2026-12-28", subject="Juan")["id"]
b = s.task_add("录 demo", due="2026-12-29")["id"]
c = s.task_add("tg 收图 connector")["id"]; s.task_update(c, status="blocked", notes="等 Juan 授权")
s.task_add("无截止的新任务")
r = pp.run(at(2026, 12, 29), store=s)
ok("sends once with attention", r["result"] == "sent" and len(sent) == 1)
t = sent[0]
ok("patrol message is English (task titles stay as written)", t.startswith("[Patrol]") and "Reply with the task number" in t)
ok("message lists overdue/today/blocked", f"Overdue T{a}" in t and f"Due today T{b}" in t and f"Blocked T{c}" in t and "等 Juan 授权" in t)
ok("fresh undated task not nagged", "无截止的新任务" not in t)
ok("same day same set: quiet", pp.run(at(2026, 12, 29, 21), store=s)["result"] == "already_reported" and len(sent) == 1)
s.task_update(a, status="done")
ok("set changed same day: sends again", pp.run(at(2026, 12, 29, 21), store=s)["result"] == "sent" and len(sent) == 2 and f"T{a}" not in sent[1])
ok("next day: reports again", pp.run(at(2026, 12, 30), store=s)["result"] == "sent" and len(sent) == 3)
ok("dry run prints, no send", pp.run(at(2026, 12, 31), dry_run=True, store=s)["result"] == "dry_run" and len(sent) == 3)
ok("dry run leaves state: real run same day still sends", pp.run(at(2026, 12, 31, 10), store=s)["result"] == "sent" and len(sent) == 4)
for x in (b, c): s.task_update(x, status="done")
ok("all clear: nothing", pp.run(at(2027, 1, 1), store=s)["result"] == "nothing")
ok("tz: 2026-12-28 23:30 UTC is 12-29 in Shanghai",
   pp.run(dt.datetime(2026, 12, 28, 23, 30, tzinfo=dt.timezone.utc), store=s)["today"] == "2026-12-29")
fails = [n for n, c in R if not c]
print(f"\n{len(R) - len(fails)}/{len(R)} PASS"); sys.exit(1 if fails else 0)
