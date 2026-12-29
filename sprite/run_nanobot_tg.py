#!/usr/bin/env python3
"""Launcher for nanobot Telegram webhook service with local tg-shim and optional Gmail env injection.

Note: setWebhook is registered during deployment and intentionally excluded from the
connector allowlist. python-telegram-bot's Updater.start_webhook() calls bot.set_webhook()
on every startup, so we no-op Bot.set_webhook / Bot.delete_webhook in-process so restarts
succeed without touching the already-registered webhook.
"""
from __future__ import annotations

import os
import sys
import threading

APP_DIR = os.environ.get("PERCH_HOME", "/home/sprite/app")
sys.path.insert(0, APP_DIR)
import tg_shim  # noqa: E402

SECRET_FILE = os.path.join(APP_DIR, ".tg_webhook_secret")
GMAIL_PW_FILE = os.path.join(APP_DIR, ".gmail_app_password")
SHIM_HOST = os.environ.get("TG_SHIM_HOST", "127.0.0.1")
SHIM_PORT = int(os.environ.get("TG_SHIM_PORT", "8090"))
SHIM_BASE = f"http://{SHIM_HOST}:{SHIM_PORT}"


def _load_secrets() -> None:
    if not os.environ.get("TG_WEBHOOK_SECRET") and os.path.exists(SECRET_FILE):
        with open(SECRET_FILE, "r", encoding="utf-8") as fh:
            os.environ["TG_WEBHOOK_SECRET"] = fh.read().strip()
    if not os.environ.get("GMAIL_APP_PASSWORD") and os.path.exists(GMAIL_PW_FILE):
        with open(GMAIL_PW_FILE, "r", encoding="utf-8") as fh:
            os.environ["GMAIL_APP_PASSWORD"] = fh.read().strip()


def _bot_token() -> str:
    """The placeholder bot token in nanobot's config; the shim then only answers requests that carry it.
    deploy.sh writes a random one per instance, so other local processes cannot drive the bot through the shim."""
    import json
    try:
        with open(os.path.expanduser("~/.nanobot/config.json"), encoding="utf-8") as fh:
            return str(json.load(fh)["channels"]["telegram"]["token"])
    except Exception:
        return ""


def _start_shim() -> None:
    gw = os.environ.get("TG_GW") or os.environ.get("TG_GATEWAY_BASE_URL")
    if not gw:
        raise RuntimeError("TG_GW environment variable is required")
    srv = tg_shim.create_server(SHIM_HOST, SHIM_PORT, gateway_base=gw, expected_token=_bot_token())
    print(f"[tg-shim] embedded listener ready on {SHIM_BASE}", flush=True)
    srv.serve_forever()


def _patch_telegram() -> None:
    from telegram import Bot
    from telegram.ext import ApplicationBuilder

    orig_build = ApplicationBuilder.build

    def patched_build(self):
        self.base_url(f"{SHIM_BASE}/bot")
        self.base_file_url(f"{SHIM_BASE}/file/bot")
        return orig_build(self)

    ApplicationBuilder.build = patched_build

    async def noop_set_webhook(self, *args, **kwargs):
        print("[run_nanobot_tg] skipped Bot.set_webhook on startup (already registered, allowlist enforced)", flush=True)
        return True

    async def noop_delete_webhook(self, *args, **kwargs):
        print("[run_nanobot_tg] skipped Bot.delete_webhook in-process", flush=True)
        return True

    Bot.set_webhook = noop_set_webhook
    Bot.delete_webhook = noop_delete_webhook


def _install_sendgate() -> None:
    """Hold every outgoing email until the owner replies /send <id> in Telegram (perch_sendgate.py)."""
    import json
    import perch_sendgate
    try:
        with open(os.path.expanduser("~/.nanobot/config.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
    except Exception:
        cfg = {}
    if not (cfg.get("channels", {}).get("email", {}) or {}).get("enabled"):
        return
    owner = os.environ.get("OWNER_CHAT") or str((cfg["channels"].get("telegram", {}).get("allowFrom") or [""])[0])
    gw = os.environ.get("TG_GW") or os.environ.get("TG_GATEWAY_BASE_URL") or ""
    if not owner or not gw:
        raise RuntimeError("send-gate: email is enabled but the owner chat or TG_GW is unknown; refusing to start")
    perch_sendgate.install(owner, gw)
    print("[run_nanobot_tg] send-gate on: outgoing email waits for the owner's /send <id>", flush=True)


def _install_pushbridge() -> None:
    """Verified agent pushes reach Perch's own Telegram session as system events (perch_pushbridge.py)."""
    import json
    import perch_pushbridge
    try:
        with open(os.path.expanduser("~/.nanobot/config.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
    except Exception:
        cfg = {}
    owner = os.environ.get("OWNER_CHAT") or str(((cfg.get("channels", {}).get("telegram", {}) or {}).get("allowFrom") or [""])[0])
    if not owner or owner == "*":
        print("[run_nanobot_tg] push bridge off: owner chat unknown", flush=True)
        return
    perch_pushbridge.install(owner)
    print("[run_nanobot_tg] push bridge on: verified pushes reach the owner's session as system events", flush=True)


def _patch_cron() -> None:
    from nanobot.cron.service import CronService

    async def noop_start(self, *args, **kwargs):
        print("[run_nanobot_tg] nanobot internal CronService.start disabled", flush=True)
        return None

    CronService.start = noop_start


def main() -> None:
    _load_secrets()

    shim_thread = threading.Thread(target=_start_shim, name="tg-shim", daemon=True)
    shim_thread.start()

    _patch_telegram()
    _install_sendgate()
    _install_pushbridge()
    _patch_cron()

    from nanobot.cli.commands import app

    sys.argv = ["nanobot", "gateway"]
    app()


if __name__ == "__main__":
    main()
 
