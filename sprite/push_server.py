#!/usr/bin/env python3
"""Perch push 服务 v0.3（灵灵）：Ed25519 公钥签名。服务端只存公钥与指纹。
- POST /push                      agent 汇报（X-Push-Agent/Ts/Nonce/Sig）
- GET/POST /enroll/<code>         一次性登记页（10 分钟、用一次）：贴公钥
- GET /confirm/<token>            只发到所有者 TG 的确认链接（一次性）
- POST /admin  （仅本机回环）      {"op":"enroll"|"revoke"|"agents","name":..} 供 nanobot 的 perch-admin 调用
沿用 v0.2.1：300 s 窗、nonce 防重放、30/min/agent、idem、jsonl 存档、blocked/question 经 tg 网关转所有者。
"""
import base64, hashlib, html, json, os, secrets, threading, time, urllib.request, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from cryptography.hazmat.primitives.serialization import load_pem_public_key, load_ssh_public_key, Encoding, PublicFormat
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.exceptions import InvalidSignature

APP = os.environ.get("PERCH_HOME", "/home/sprite/app")
ROSTER = os.path.join(APP, "push_agents.json")
DATA = os.environ.get("PUSH_DATA", "/home/sprite/data/push")
PUBLIC_BASE = os.environ.get("PUBLIC_BASE", "")      # 本 service 的公网根，用于拼 enroll/confirm 链接
TG_GW, OWNER_CHAT = os.environ.get("TG_GW"), os.environ.get("OWNER_CHAT")
WINDOW, RATE, MAXTXT, ENROLL_TTL = 300, 30, 4000, 600
KINDS = {"progress", "done", "blocked", "question", "fyi"}
ROUTE = {"blocked": "user", "question": "user", "done": "board", "progress": "board", "fyi": "board"}
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
lock = threading.Lock()
nonces, hits, idems = {}, {}, {}
enrolls = {}   # code -> {name, exp, used}
confirms = {}  # token -> {name, exp}

def now(): return time.time()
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
    if not all((name, ts, nonce, sig)): return reject("unauthorized", "missing X-Push headers", 401)
    ent = load_roster().get(name)
    if not ent or ent.get("status") != "active": return reject("unauthorized", "unknown or inactive agent", 401)
    msg = f"{ts}\n{nonce}\n{hashlib.sha256(body).hexdigest()}".encode()
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(ent["pub"])).verify(base64.b64decode(sig), msg)
    except (InvalidSignature, ValueError): return reject("bad_signature", "signature mismatch", 401)
    try: tsv = int(ts)
    except ValueError: return reject("stale_timestamp", "bad ts", 401)
    if abs(t - tsv) > WINDOW: return reject("stale_timestamp", "ts outside 300 s", 401)
    with lock:
        for k, v in list(nonces.items()):
            if t - v > WINDOW: del nonces[k]
        if (name, nonce) in nonces: return reject("replayed_nonce", "nonce reused", 401)
        nonces[(name, nonce)] = t
        q = [x for x in hits.get(name, []) if t - x < 60]
        if len(q) >= RATE:
            hits[name] = q; return err("rate_limited", "30/min per agent", 429, int(60 - (t - q[0])) + 1)
        q.append(t); hits[name] = q
    try: p = json.loads(body)
    except Exception: return err("invalid_args", "body not JSON", 400)
    if p.get("kind") not in KINDS or not isinstance(p.get("text"), str) or not p["text"] or len(p["text"]) > MAXTXT:
        return err("invalid_args", "kind/text invalid", 400)
    idem = p.get("idem")
    with lock:
        if idem and (name, idem) in idems:
            return 200, {"ok": True, "id": idems[(name, idem)], "stored": False, "dup": True, "retry_after_s": None}
        pid = f"p_{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}_{name}_{secrets.token_hex(2)}"
        if idem: idems[(name, idem)] = pid
    rec = {"id": pid, "ts_utc": int(t), "agent": name, "sig_ok": True, "kind": p["kind"], "task": p.get("task"),
           "text": p["text"], "ref": p.get("ref"), "idem": idem, "routed": ROUTE[p["kind"]]}
    if rec["routed"] == "user":
        head = f"[{name} · {p['kind']}" + (f" · {p['task']}" if p.get("task") else "") + "]"
        rec["notify"] = tg_send(head + "\n" + p["text"] + (f"\n{p['ref']}" if p.get("ref") else ""))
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
                     "last_push": e.get("last_push")} for n, e in load_roster().items()]}
    if not name or not all(c.isalnum() or c in "-_" for c in name) or len(name) > 40:
        return err("invalid_args", "name: [A-Za-z0-9_-]{1,40}", 400)
    if op == "enroll":
        code = secrets.token_urlsafe(32)
        with lock: enrolls[code] = {"name": name, "exp": now() + ENROLL_TTL, "used": False}
        audit("enroll_issued", name=name)
        return 200, {"ok": True, "url": f"{PUBLIC_BASE}/enroll/{code}", "expires_in_s": ENROLL_TTL}
    if op == "revoke":
        with lock:
            r = load_roster(); hit = r.pop(name, None); save_roster(r)
        audit("revoked", name=name, fp8=hit["fp"][7:15] if hit else None)
        return (200, {"ok": True, "revoked": name}) if hit else err("not_found", "no such agent", 404)
    return err("invalid_args", "op: enroll|revoke|agents", 400)

# ---------- enroll pages ----------
PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width"><title>Perch enrollment</title>
<body style="font-family:sans-serif;max-width:560px;margin:40px auto;padding:0 16px">{body}</body>"""
def form(name, code, msg=""):
    return PAGE.format(body=f"""<h2>登记 agent：{html.escape(name)}</h2><p>{msg}</p>
<form method=post action="/enroll/{code}"><p>粘贴该 agent 的 Ed25519 公钥（ssh-ed25519 … 或 PEM）。只贴公钥，不要贴私钥。</p>
<textarea name=pub rows=6 style="width:100%" required></textarea><p><button>提交</button></p></form>""")

def enroll_get(code):
    e = enrolls.get(code)
    if not e or e["used"] or now() > e["exp"]: return 410, PAGE.format(body="<p>链接已失效。请让所有者重新发起。</p>")
    return 200, form(e["name"], code)

def enroll_post(code, body):
    with lock:
        e = enrolls.get(code)
        if not e or e["used"] or now() > e["exp"]: return 410, PAGE.format(body="<p>链接已失效。</p>")
        pub_txt = urllib.parse.parse_qs(body.decode(errors="replace")).get("pub", [""])[0]
        if "PRIVATE KEY" in pub_txt:
            audit("enroll_private_key_refused", name=e["name"])
            return 400, form(e["name"], code, "这是私钥，已拒收且未保存。请贴 .pub 公钥。")
        try: pub, fp = parse_pub(pub_txt)
        except Exception: return 400, form(e["name"], code, "格式不对：需要 Ed25519 公钥。")
        e["used"] = True
        r = load_roster(); r[e["name"]] = {"pub": pub, "fp": fp, "status": "pending", "since": int(now())}; save_roster(r)
        tok = secrets.token_urlsafe(32); confirms[tok] = {"name": e["name"], "exp": now() + ENROLL_TTL}
    audit("enroll_submitted", name=e["name"], fp8=fp[7:15])
    sent = tg_send(f"登记 agent「{e['name']}」，指纹 {fp[:15]}…\n是你发起的就点确认（10 分钟内有效）：\n{PUBLIC_BASE}/confirm/{tok}\n不是你就忽略，它不会生效。")
    return 200, PAGE.format(body=f"<p>已收到，指纹 <code>{fp[:15]}…</code>。等所有者在 TG 确认后生效。</p><p>({sent})</p>")

def confirm_get(tok):
    with lock:
        c = confirms.pop(tok, None)
        if not c or now() > c["exp"]: return 410, PAGE.format(body="<p>确认链接已失效。</p>")
        r = load_roster(); ent = r.get(c["name"])
        if not ent: return 404, PAGE.format(body="<p>该 agent 已不在名册。</p>")
        ent["status"] = "active"; save_roster(r)
    audit("enroll_confirmed", name=c["name"], fp8=ent["fp"][7:15])
    return 200, PAGE.format(body=f"<p>已确认：{html.escape(c['name'])} 现在可以 push 了。</p>")

class H(BaseHTTPRequestHandler):
    def _send(self, status, payload, ctype="application/json"):
        data = payload if isinstance(payload, bytes) else (json.dumps(payload).encode() if ctype == "application/json" else payload.encode())
        self.send_response(status); self.send_header("Content-Type", ctype + "; charset=utf-8")
        if isinstance(payload, dict) and payload.get("retry_after_s"): self.send_header("Retry-After", str(payload["retry_after_s"]))
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def _local(self):
        return self.client_address[0] in ("127.0.0.1", "::1") and "x-sprite-public-internet" not in {k.lower() for k in self.headers}
    def do_GET(self):
        parts = self.path.split("?")[0].strip("/").split("/")
        if len(parts) == 2 and parts[0] == "enroll": return self._send(*enroll_get(parts[1]), ctype="text/html")
        if len(parts) == 2 and parts[0] == "confirm": return self._send(*confirm_get(parts[1]), ctype="text/html")
        self._send(*err("not_found", "no such path", 404))
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0); body = self.rfile.read(min(n, 64 * 1024))
        parts = self.path.split("?")[0].strip("/").split("/")
        if parts == ["push"] or parts == [""]: return self._send(*handle_push(self.headers, body))
        if len(parts) == 2 and parts[0] == "enroll": return self._send(*enroll_post(parts[1], body), ctype="text/html")
        if parts == ["admin"]:
            if not self._local(): return self._send(*err("denied", "admin is loopback-only", 403))
            try: return self._send(*handle_admin(json.loads(body or b"{}")))
            except json.JSONDecodeError: return self._send(*err("invalid_args", "body not JSON", 400))
        self._send(*err("not_found", "no such path", 404))
    def log_message(self, *a): pass

if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8082"))), H).serve_forever()
