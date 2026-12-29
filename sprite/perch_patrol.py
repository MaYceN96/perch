#!/usr/bin/env python3
"""perch-patrol: scheduled sweep of the task board (run by a Sprite Automation).

Reads open tasks from perch-memory's SQLite, picks what needs the owner's attention
(overdue, due today, blocked, stale), and sends the owner at most one short Telegram
message through the tg-bot connector. No LLM call, no keys on disk: the connector
gateway injects the bot token.

Quiet by design:
  - nothing to report -> no message;
  - the same set of tasks is reported at most once per local day (state file);
  - --dry-run (or PERCH_PATROL_DRY_RUN=1) prints the message instead of sending and leaves the
    state file untouched, so a real run the same day still reports.

Env:
  PERCH_MEMORY_DB   default /home/sprite/data/memory/memory.db
  PERCH_PATROL_STATE default /home/sprite/data/memory/patrol.json
  PERCH_TZ          owner's IANA time zone, default Asia/Shanghai
  PERCH_STALE_DAYS  default 3
  OWNER_CHAT        owner's Telegram chat id (or file /home/sprite/app/.owner_chat)
  TG_GW             tg-bot connector gateway base (else: sprite-env connectors find $TG_CONNECTOR)
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

APP = os.environ.get("PERCH_HOME", os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP)
import perch_memory as pm  # noqa: E402

STATE = os.environ.get("PERCH_PATROL_STATE", "/home/sprite/data/memory/patrol.json")
TZ = ZoneInfo(os.environ.get("PERCH_TZ", "Asia/Shanghai"))
STALE = float(os.environ.get("PERCH_STALE_DAYS", "3"))
LABELS = (("overdue", "Overdue"), ("due_today", "Due today"), ("blocked", "Blocked"), ("stale", "Untouched for days"))


def compose(report: dict) -> str:
    lines = ["[Patrol] A few tasks need your attention:"]
    for key, label in LABELS:
        for t in report[key][:5]:
            due = f" (due {t['due']})" if t["due"] else ""
            note = f": {t['notes'][:60]}" if key == "blocked" and t["notes"] else ""
            lines.append(f"• {label} T{t['id']} {t['title']}{due}{note}")
    lines.append("Reply with the task number, e.g. \"T3 done\", \"T2 move to 12-31\" or \"T5 drop\", and I'll update the task board.")
    return "\n".join(lines)


def fingerprint(report: dict) -> str:
    ids = sorted(f"{k}:{t['id']}:{t['status']}:{t['due']}" for k, _ in LABELS for t in report[k])
    return hashlib.sha256("|".join(ids).encode()).hexdigest()[:16]


def _owner() -> str:
    o = os.environ.get("OWNER_CHAT", "")
    p = Path(APP, ".owner_chat")
    if not o and p.exists():
        o = p.read_text().strip()
    if not o:
        raise SystemExit("perch-patrol: OWNER_CHAT not set")
    return o


def _gateway() -> str:
    gw = os.environ.get("TG_GW", "")
    if not gw:
        out = subprocess.run(["sprite-env", "connectors", "find", os.environ.get("TG_CONNECTOR", "tg-bot")],
                             capture_output=True, text=True, check=True).stdout
        gw = json.loads(out)["connector"]["gateway_base_url"]
    return gw.rstrip("/")


def send(text: str) -> int:
    body = json.dumps({"chat_id": _owner(), "text": text, "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(_gateway() + "/sendMessage", data=body, method="POST",
                                 headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.status


def run(now: dt.datetime | None = None, dry_run: bool = False, store: pm.Store | None = None) -> dict:
    now = now or dt.datetime.now(TZ)
    today = now.astimezone(TZ).date().isoformat()
    store = store or pm.Store(mirror="")
    report = store.patrol(today, STALE)
    if not report["needs_attention"]:
        return {"result": "nothing", "today": today}
    fp = fingerprint(report)
    sp = Path(STATE)
    state = json.loads(sp.read_text()) if sp.exists() else {}
    if state.get("day") == today and state.get("fp") == fp:
        return {"result": "already_reported", "today": today}
    text = compose(report)
    if dry_run:
        # A dry run must not touch the state file, or a real run later the same day would be
        # skipped as already_reported.
        print(text)
        return {"result": "dry_run", "today": today, "text": text}
    out = {"result": "sent", "status": send(text), "today": today}
    sp.parent.mkdir(parents=True, exist_ok=True)
    tmp = sp.with_suffix(".tmp")
    tmp.write_text(json.dumps({"day": today, "fp": fp, "at": now.isoformat()}))
    os.replace(tmp, sp)
    return out


if __name__ == "__main__":
    dry = "--dry-run" in sys.argv or os.environ.get("PERCH_PATROL_DRY_RUN") == "1"
    print(json.dumps(run(dry_run=dry), ensure_ascii=False))
