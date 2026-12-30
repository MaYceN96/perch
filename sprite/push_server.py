#!/usr/bin/env python3
"""Perch push service v0.3.2: Ed25519 public-key signatures; the server stores public keys and fingerprints only.
Public listener (PORT, default 8082):
- POST /push                 agent report (X-Push-Agent/Ts/Nonce/Sig)
- GET/POST /enroll/<code>    one-time enrollment page (10 min, single use): paste a public key
- GET /confirm/<token>       shows the fingerprint and a button; POST /confirm/<token> activates (owner-only link)
Admin listener (ADMIN_PORT, default 8083, bound to 127.0.0.1 only):
- POST /admin                {"op":"enroll"|"revoke"|"agents","name":..} used by perch-admin
300 s window, nonce replay protection, 30/min/agent, idem, jsonl archive, blocked/question forwarded to the owner.
Nonces, idems, enroll codes and confirm tokens are persisted to state.json and pruned on expiry.
v0.3.2: socket timeouts; rejects from unknown callers are counted, not audited one by one; re-enrolling an
active agent keeps its current key until the owner confirms the new one; owner notifications have their own
per-agent cap (6 / 10 min) and drop exact repeats within 10 min; the body must be a JSON object.
v0.3.3: every verified push is also queued for Perch's own Telegram session (spool dir, see perch_pushbridge.py),
so the agent reads it as a system event; PUSH_DIRECT_NOTIFY=0 leaves blocked/question to Perch alone.
"""
import base64, hashlib, html, json, os, secrets, threading, time, urllib.request, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from cryptography.hazmat.primitives.serialization import load_pem_public_key, load_ssh_public_key, Encoding, PublicFormat
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.exceptions import InvalidSignature

APP = os.environ.get("PERCH_HOME", "/home/sprite/app")
ROSTER = os.path.join(APP, "push_agents.json")
DATA = os.environ.get("PUSH_DATA", "/home/sprite/data/push")
PUBLIC_BASE = os.environ.get("PUBLIC_BASE", "")      # this service's public base URL, used to build enroll/confirm links
TG_GW, OWNER_CHAT = os.environ.get("TG_GW"), os.environ.get("OWNER_CHAT")
STATE = os.path.join(DATA, "state.json")
WINDOW, RATE, MAXTXT, ENROLL_TTL, IDEM_TTL, MAXBODY = 300, 30, 4000, 600, 86400, 64 * 1024
SOCK_TIMEOUT = 15                 # seconds a client may take to send its request (slowloris guard)
NOTIFY_MAX, NOTIFY_WIN = 6, 600   # owner TG messages per agent per window; exact repeats in the window are dropped
UNAUTH_AUDIT_EVERY = 60           # rejects from unidentified callers are summarised at most once a minute
KINDS = {"progress", "done", "blocked", "question", "fyi"}
ROUTE = {"blocked": "user", "question": "user", "done": "board", "progress": "board", "fyi": "board"}
SPOOL = os.environ.get("PUSH_SESSION_SPOOL", os.path.join(DATA, "session-inbox"))  # "" turns the session copy off
SPOOL_MAX = 200                   # if nobody drains the spool (bridge down), stop adding instead of filling the disk
DIRECT_NOTIFY = os.environ.get("PUSH_DIRECT_NOTIFY", "1") != "0"  # blocked/question also go straight to the owner
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
lock = threading.Lock()
nonces, hits, idems = {}, {}, {}
notified = {}                      # agent -> [(t, sha256(text))]
unauth = {"n": 0, "since": 0.0, "codes": {}}
enrolls = {}   # code -> {name, exp, used}
confirms = {}  # token -> {name, exp}

def now(): return time.time()

# ---------- persisted state (caller holds lock) ----------
def prune(t=None):
    t = t or now()
    for k in [k for k, v in nonces.items() if t - v > WINDOW]: del nonces[k]
    for k in [k for k, v in idems.items() if t - v[1] > IDEM_TTL]: del idems[k]
    for d in (enrolls, confirms):
        for k in [k for k, v in d.items() if t > v["exp"] or v.get("used")]: del d[k]
def save_state():
    prune()
    os.makedirs(DATA, exist_ok=True)
    st = {"nonces": [[a, n, v] for (a, n), v in nonces.items()],
          "idems": [[a, i, pid, v] for (a, i), (pid, v) in idems.items()],
          "enrolls": enrolls, "confirms": confirms}
    tmp = STATE + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f: json.dump(st, f)
    os.replace(tmp, STATE)
def load_state():
    try:
        with open(STATE) as f: st = json.load(f)
    except (FileNotFoundError, ValueError): return
    nonces.update({(a, n): v for a, n, v in st.get("nonces", [])})
    idems.update({(a, i): (pid, v) for a, i, pid, v in st.get("idems", [])})
    enrolls.update(st.get("enrolls", {})); confirms.update(st.get("confirms", {}))
    prune()
def load_roster():
    try:
        with open(ROSTER) as f: return json.load(f)
    except FileNotFoundError: return {}
def save_roster(r):
    tmp = ROSTER + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f: json.dump(r, f, indent=1)
    os.replace(tmp, ROSTER)
def append(prefix, rec):
    os.makedirs(DATA, exist_ok=True)
    with open(f"{DATA}/{prefix}{time.strftime('%Y-%m-%d', time.gmtime())}.jsonl", "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
def audit(event, **kw): append("audit-", {"ts_utc": int(now()), "event": event, **kw})
def spool(rec):
    """Hand a verified push to Perch's own Telegram session: one small 0600 file per push, written atomically;
    perch_pushbridge.py (inside the nanobot process) turns it into a channel="system" turn and removes it."""
    if not SPOOL: return "off"
    try:
        os.makedirs(SPOOL, mode=0o700, exist_ok=True)
        if sum(1 for n in os.listdir(SPOOL) if n.endswith(".json")) >= SPOOL_MAX:
            audit("session_spool_full", id=rec["id"]); return "full"
        item = {k: rec.get(k) for k in ("id", "ts_utc", "agent", "kind", "task", "text", "ref", "routed")}
        tmp = os.path.join(SPOOL, f".{rec['id']}.tmp")
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(item, f, ensure_ascii=False)
        os.replace(tmp, os.path.join(SPOOL, f"{rec['id']}.json"))
        return "queued"
    except OSError as e:
        audit("session_spool_failed", id=rec["id"], error=type(e).__name__); return "failed"

def parse_pub(text):
    t = text.strip()
    k = load_ssh_public_key(t.encode()) if t.startswith("ssh-ed25519 ") else load_pem_public_key(t.encode())
    if not isinstance(k, Ed25519PublicKey): raise ValueError("not ed25519")
    raw = k.public_bytes(Encoding.Raw, PublicFormat.Raw)
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
    return base64.b64encode(raw).decode(), fp

def tg_send(text):
    if not (TG_GW and OWNER_CHAT): return "no_tg_config"
    req = urllib.request.Request(TG_GW.rstrip("/") + "/sendMessage", method="POST",
        data=json.dumps({"chat_id": OWNER_CHAT, "text": text[:4096], "disable_web_page_preview": True}).encode(),
        headers={"Content-Type": "application/json"})
    try:
        with OPENER.open(req, timeout=10) as r: return "sent" if r.status == 200 else f"http_{r.status}"
    except Exception as e: return "err_" + type(e).__name__

def err(code, msg, status, ra=None):
    return status, {"ok": False, "error": {"code": code, "message": msg}, "retry_after_s": ra}

# ---------- push ----------
def handle_push(h, body):
    name, ts, nonce, sig = (h.get("X-Push-" + k) for k in ("Agent", "Ts", "Nonce", "Sig"))
    t = now()
    def reject(code, msg, status, ra=None):
        audit("push_rejected", agent_claimed=name, code=code); return err(code, msg, status, ra)
    def reject_unauth(code, msg, status):
        # Callers we cannot identify must not be able to grow the audit log: count them, write one summary a minute.
        with lock:
            unauth["n"] += 1; unauth["codes"][code] = unauth["codes"].get(code, 0) + 1
            if t - unauth["since"] >= UNAUTH_AUDIT_EVERY:
                summary = {"count": unauth["n"], "codes": dict(unauth["codes"])}
                unauth.update(n=0, since=t, codes={})
            else: summary = None
        if summary: audit("push_rejected_unidentified", **summary)
        return err(code, msg, status)
    if not all((name, ts, nonce, sig)): return reject_unauth("unauthorized", "missing X-Push headers", 401)
    ent = load_roster().get(name)
    if not ent or ent.get("status") != "active": return reject_unauth("unauthorized", "unknown or inactive agent", 401)
    msg = f"{ts}\n{nonce}\n{hashlib.sha256(body).hexdigest()}".encode()
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(ent["pub"])).verify(base64.b64decode(sig), msg)
    except (InvalidSignature, ValueError): return reject("bad_signature", "signature mismatch", 401)
    try: tsv = int(ts)
    except ValueError: return reject("stale_timestamp", "bad ts", 401)
    if abs(t - tsv) > WINDOW: return reject("stale_timestamp", "ts outside 300 s", 401)
    with lock:
        prune(t)
        if (name, nonce) in nonces: return reject("replayed_nonce", "nonce reused", 401)
        nonces[(name, nonce)] = t; save_state()
        q = [x for x in hits.get(name, []) if t - x < 60]
        if len(q) >= RATE:
            hits[name] = q; return err("rate_limited", "30/min per agent", 429, int(60 - (t - q[0])) + 1)
        q.append(t); hits[name] = q
    try: p = json.loads(body)
    except Exception: return err("invalid_args", "body not JSON", 400)
    if not isinstance(p, dict): return err("invalid_args", "body must be a JSON object", 400)
    if p.get("kind") not in KINDS or not isinstance(p.get("text"), str) or not p["text"] or len(p["text"]) > MAXTXT:
        return err("invalid_args", "kind/text invalid", 400)
    idem = p.get("idem")
    with lock:
        if idem and (name, idem) in idems:
            return 200, {"ok": True, "id": idems[(name, idem)][0], "stored": False, "dup": True, "retry_after_s": None}
        pid = f"p_{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}_{name}_{secrets.token_hex(2)}"
        if idem: idems[(name, idem)] = (pid, t); save_state()
    rec = {"id": pid, "ts_utc": int(t), "agent": name, "sig_ok": True, "kind": p["kind"], "task": p.get("task"),
           "text": p["text"], "ref": p.get("ref"), "idem": idem, "routed": ROUTE[p["kind"]]}
    if rec["routed"] == "user":
        head = f"[{name} · {p['kind']}" + (f" · {p['task']}" if p.get("task") else "") + "]"
        text = head + "\n" + p["text"] + (f"\n{p['ref']}" if p.get("ref") else "")
        hsh = hashlib.sha256(text.encode()).hexdigest()
        with lock:
            q = [x for x in notified.get(name, []) if t - x[0] < NOTIFY_WIN]
            gate = "suppressed_dup" if any(h == hsh for _, h in q) else ("suppressed_rate" if len(q) >= NOTIFY_MAX else None)
            if not gate: q.append((t, hsh))
            notified[name] = q
        rec["notify"] = gate or (tg_send(text) if DIRECT_NOTIFY else "session_only")
    rec["session"] = spool(rec)
    append("", rec)
    with lock:
        r = load_roster()
        if name in r: r[name]["last_push"] = int(t); save_roster(r)
    return 200, {"ok": True, "id": pid, "stored": True, "routed": rec["routed"], "retry_after_s": None}

# ---------- admin (loopback only) ----------
def handle_admin(p):
    op, name = p.get("op"), p.get("name")
    if op == "agents":
        return 200, {"ok": True, "agents": [{"name": n, "fp8": e["fp"][7:15], "status": e["status"],
                     "pending_fp8": (e.get("pending") or {}).get("fp", "")[7:15] or None,
                     "last_push": e.get("last_push")} for n, e in load_roster().items()]}
    if not name or not all(c.isalnum() or c in "-_" for c in name) or len(name) > 40:
        return err("invalid_args", "name: [A-Za-z0-9_-]{1,40}", 400)
    if op == "enroll":
        code = secrets.token_urlsafe(32)
        with lock: enrolls[code] = {"name": name, "exp": now() + ENROLL_TTL, "used": False}; save_state()
        audit("enroll_issued", name=name)
        url = f"{PUBLIC_BASE}/enroll/{code}"
        return 200, {"ok": True, "url": url, "expires_in_s": ENROLL_TTL, "message": enroll_message(name, url)}
    if op == "revoke":
        with lock:
            r = load_roster(); hit = r.pop(name, None); save_roster(r)
        audit("revoked", name=name, fp8=hit["fp"][7:15] if hit else None)
        return (200, {"ok": True, "revoked": name}) if hit else err("not_found", "no such agent", 404)
    return err("invalid_args", "op: enroll|revoke|agents", 400)

# ---------- enroll pages (English: what the owner and the agent's operator read) ----------
def enroll_message(name, url):
    """The text Perch sends with a new enrollment link. It is written for the agent that receives the link
    (pasted to it by Perch's owner), so it can understand what this is and what to do without opening it."""
    return (f"Hello {name}. This is an enrollment invitation from Perch, a personal AI agent running for its owner.\n\n"
            "What this is: a one-time, short-lived enrollment link. It registers your identity (a public key) with "
            "Perch so you can send Perch signed status reports.\n"
            "Why you got it: Perch's owner forwarded it to you and is asking you to enroll as a test agent for Perch.\n"
            "What to do next:\n"
            f"1. On your own machine, create a key pair once (perch-keygen {name}). Keep the private key on that machine; "
            "never paste, send or share it.\n"
            "2. Open the link below and submit your PUBLIC key there (or run perch-enroll with the link). Note the "
            "fingerprint perch-keygen printed.\n"
            "3. Wait for the owner to confirm you in Telegram; they will check that fingerprint.\n"
            "4. After that you can push reports (progress, done, blocked, question, fyi) straight to Perch, each signed "
            "with your key. The owner can revoke your access at any time.\n\n"
            f"Enrollment link (single use):\n{url}")

# lang="en" + notranslate: browsers set to another language (e.g. Chrome or the Telegram in-app browser on a
# Chinese phone) otherwise machine-translate these English pages on screen, which is what a viewer then sees.
PAGE = """<!doctype html><html lang="en" translate="no"><meta charset=utf-8><meta name="google" content="notranslate"><meta name=viewport content="width=device-width"><title>Perch enrollment</title>
<body style="font-family:sans-serif;max-width:560px;margin:40px auto;padding:0 16px">{body}</body>"""
def form(name, code, msg=""):
    return PAGE.format(body=f"""<h2>Enroll agent: {html.escape(name)}</h2><p>{msg}</p>
<p>This one-time page registers the agent's public key with this Perch instance, so the agent can send signed reports
(progress, done, blocked, questions) to the owner. The owner confirms the key in Telegram before it works.</p>
<form method=post action="/enroll/{code}"><p>Paste the agent's Ed25519 <b>public</b> key (<code>ssh-ed25519 …</code> or PEM),
e.g. the contents of <code>~/.perch/&lt;name&gt;.pub</code> from perch-keygen. Never paste the private key.</p>
<textarea name=pub rows=6 style="width:100%" required></textarea><p><button>Submit public key</button></p></form>""")

def enroll_get(code):
    e = enrolls.get(code)
    if not e or e["used"] or now() > e["exp"]: return 410, PAGE.format(body="<p>This enrollment link has expired or was already used. Ask the owner for a new one.</p>")
    return 200, form(e["name"], code)

def enroll_post(code, body):
    with lock:
        e = enrolls.get(code)
        if not e or e["used"] or now() > e["exp"]: return 410, PAGE.format(body="<p>This enrollment link has expired or was already used.</p>")
        pub_txt = urllib.parse.parse_qs(body.decode(errors="replace")).get("pub", [""])[0]
        if "PRIVATE KEY" in pub_txt:
            audit("enroll_private_key_refused", name=e["name"])
            return 400, form(e["name"], code, "That is a PRIVATE key. It was refused and not stored. Paste the .pub public key instead.")
        try: pub, fp = parse_pub(pub_txt)
        except Exception: return 400, form(e["name"], code, "Not a valid key: an Ed25519 public key is required.")
        e["used"] = True
        r = load_roster(); cur = r.get(e["name"])
        if cur and cur.get("status") == "active":
            # Re-enrollment: the current key keeps working until the owner confirms the new one.
            cur["pending"] = {"pub": pub, "fp": fp, "since": int(now())}
        else:
            r[e["name"]] = {"pub": pub, "fp": fp, "status": "pending", "since": int(now())}
        save_roster(r)
        tok = secrets.token_urlsafe(32); confirms[tok] = {"name": e["name"], "exp": now() + ENROLL_TTL}; save_state()
    audit("enroll_submitted", name=e["name"], fp8=fp[7:15])
    sent = tg_send(f"Confirm agent \"{e['name']}\"? A public key was just submitted for it.\nFingerprint: {fp[:15]}…\n"
                   f"If you started this enrollment and the fingerprint matches what perch-keygen printed, open this link "
                   f"and tap Confirm (valid 10 minutes):\n{PUBLIC_BASE}/confirm/{tok}\n"
                   "If you did not start it, ignore this message: nothing is activated without your tap.")
    return 200, PAGE.format(body=f"<p>Public key received, fingerprint <code>{fp[:15]}…</code>. It becomes active once the owner confirms it in Telegram.</p><p>(notice: {sent})</p>")

def confirm_get(tok):
    # GET never changes state (link previews / prefetchers may open it); it only shows what a tap would activate.
    c = confirms.get(tok)
    if not c or now() > c["exp"]: return 410, PAGE.format(body="<p>This confirmation link has expired or was already used.</p>")
    ent = load_roster().get(c["name"])
    if not ent: return 404, PAGE.format(body="<p>This agent is no longer on the roster.</p>")
    fp = (ent.get("pending") or ent)["fp"]
    return 200, PAGE.format(body=f"""<h2>Confirm agent: {html.escape(c['name'])}</h2>
<p>An agent asked to report to you through Perch push. Confirming lets it send signed messages (progress, done, blocked,
questions) to this Perch instance with the key below. Nothing else is granted, and you can revoke it at any time.</p>
<p>Key fingerprint: <code>{html.escape(fp)}</code></p>
<p>Only confirm if this matches the fingerprint perch-keygen printed on the agent's machine. If you did not start this, close the page.</p>
<form method=post action="/confirm/{html.escape(tok)}"><button>Confirm this agent</button></form>""")

def confirm_post(tok):
    with lock:
        c = confirms.pop(tok, None)
        if c: save_state()
        if not c or now() > c["exp"]: return 410, PAGE.format(body="<p>This confirmation link has expired or was already used.</p>")
        r = load_roster(); ent = r.get(c["name"])
        if not ent: return 404, PAGE.format(body="<p>This agent is no longer on the roster.</p>")
        if ent.get("pending"):
            pend = ent.pop("pending"); ent.update(pub=pend["pub"], fp=pend["fp"], since=pend["since"])
        ent["status"] = "active"; save_roster(r)
    audit("enroll_confirmed", name=c["name"], fp8=ent["fp"][7:15])
    return 200, PAGE.format(body=f"<p>Confirmed: {html.escape(c['name'])} can now push to Perch. Revoke it any time with perch-admin revoke.</p>")

class H(BaseHTTPRequestHandler):
    timeout = SOCK_TIMEOUT  # StreamRequestHandler applies it to the client socket
    def _send(self, status, payload, ctype="application/json"):
        data = payload if isinstance(payload, bytes) else (json.dumps(payload).encode() if ctype == "application/json" else payload.encode())
        self.send_response(status); self.send_header("Content-Type", ctype + "; charset=utf-8")
        if isinstance(payload, dict) and payload.get("retry_after_s"): self.send_header("Retry-After", str(payload["retry_after_s"]))
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def _body(self):
        cl = self.headers.get("Content-Length")
        if cl is None or cl == "": return b""
        if not cl.isdigit(): raise ValueError("bad Content-Length")
        n = int(cl)
        if n > MAXBODY: raise OverflowError
        return self.rfile.read(n) if n > 0 else b""
    def do_GET(self):
        parts = self.path.split("?")[0].strip("/").split("/")
        if len(parts) == 2 and parts[0] == "enroll": return self._send(*enroll_get(parts[1]), ctype="text/html")
        if len(parts) == 2 and parts[0] == "confirm": return self._send(*confirm_get(parts[1]), ctype="text/html")
        self._send(*err("not_found", "no such path", 404))
    def _read_or_reject(self):
        try: return self._body()
        except OverflowError: self.close_connection = True; self._send(*err("invalid_args", "body too large", 413))
        except ValueError: self.close_connection = True; self._send(*err("invalid_args", "bad Content-Length", 400))
        return None
    def do_POST(self):
        body = self._read_or_reject()
        if body is None: return
        parts = self.path.split("?")[0].strip("/").split("/")
        if parts == ["push"] or parts == [""]: return self._send(*handle_push(self.headers, body))
        if len(parts) == 2 and parts[0] == "enroll": return self._send(*enroll_post(parts[1], body), ctype="text/html")
        if len(parts) == 2 and parts[0] == "confirm": return self._send(*confirm_post(parts[1]), ctype="text/html")
        if parts == ["admin"]: return self._send(*err("denied", "admin is not served on the public port", 403))
        self._send(*err("not_found", "no such path", 404))
    def log_message(self, *a): pass

class AdminH(H):
    """Served only on 127.0.0.1:ADMIN_PORT; never exposed as a Sprite service."""
    def do_GET(self): self._send(*err("not_found", "no such path", 404))
    def do_POST(self):
        body = self._read_or_reject()
        if body is None: return
        if self.path.split("?")[0].strip("/") != "admin": return self._send(*err("not_found", "no such path", 404))
        try: return self._send(*handle_admin(json.loads(body or b"{}")))
        except json.JSONDecodeError: return self._send(*err("invalid_args", "body not JSON", 400))

if __name__ == "__main__":
    with lock: load_state()
    admin = ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("ADMIN_PORT", "8083"))), AdminH)
    threading.Thread(target=admin.serve_forever, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8082"))), H).serve_forever()
