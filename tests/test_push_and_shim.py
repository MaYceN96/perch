#!/usr/bin/env python3
"""Local tests for push_server.py and tg_shim.py (no network: a fake gateway on 127.0.0.1 stands in for the connector)."""
import base64, hashlib, json, os, secrets, socket, sys, tempfile, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.environ.get("PERCH_APP_DIR") or next(
    (p for p in (os.path.join(HERE, "..", "sprite"), os.path.join(HERE, ".."), "/home/sprite/app") if os.path.exists(os.path.join(p, "push_server.py"))),
    os.path.join(HERE, "..", "sprite"))
D = tempfile.mkdtemp()
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"  # the fake gateway is local
os.environ.update(PERCH_HOME=D, PUSH_DATA=os.path.join(D, "push"), PUBLIC_BASE="https://push.example")
sys.path.insert(0, APP)
R = []
def ok(n, c): R.append((n, bool(c))); print(("PASS " if c else "FAIL ") + n)

# ---- fake connector gateway -------------------------------------------------
seen = []
class GW(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def _reply(self):
        n = int(self.headers.get("Content-Length") or 0); body = self.rfile.read(n) if n else b""
        seen.append((self.command, self.path, body))
        out = json.dumps({"ok": True, "result": {"path": self.path}}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)
    do_GET = do_POST = _reply
    def log_message(self, *a): pass
gw = ThreadingHTTPServer(("127.0.0.1", 0), GW); threading.Thread(target=gw.serve_forever, daemon=True).start()
GW_BASE = f"http://127.0.0.1:{gw.server_port}/gw"

def call(url, method="GET", body=None, headers=None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as r: return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try: return e.code, json.loads(raw or b"{}")
        except ValueError: return e.code, {"raw": raw[:200]}

# ---- tg_shim ----------------------------------------------------------------
import tg_shim
TOK = "0:" + secrets.token_hex(8)
shim = tg_shim.create_server("127.0.0.1", 0, gateway_base=GW_BASE, expected_token=TOK)
threading.Thread(target=shim.serve_forever, daemon=True).start()
S = f"http://127.0.0.1:{shim.server_port}"
ok("shim health", call(S + "/health")[0] == 200)
st, js = call(f"{S}/bot{TOK}/sendMessage", "POST", b'{"chat_id":1,"text":"hi"}', {"Content-Type": "application/json"})
ok("shim forwards allowed method", st == 200 and seen[-1][1] == "/gw/sendMessage" and b'"hi"' in seen[-1][2])
n = len(seen)
ok("shim refuses unlisted method (deleteWebhook)", call(f"{S}/bot{TOK}/deleteWebhook", "POST", b"{}")[0] == 403 and len(seen) == n)
ok("shim refuses unlisted method (logOut)", call(f"{S}/bot{TOK}/logOut", "POST", b"{}")[0] == 403 and len(seen) == n)
ok("shim refuses wrong token", call(f"{S}/bot0:wrong/getMe")[0] == 401 and len(seen) == n)
ok("shim refuses missing token path", call(f"{S}/getMe")[0] in (401, 404) and len(seen) == n)
for bad in ("/../admin", "/getMe/..", "/%2e%2e/admin", "/getMe%2F..%2Fx", "/getMe\\..\\x"):
    ok("shim refuses traversal " + bad, call(f"{S}/bot{TOK}{bad}")[0] == 400 and len(seen) == n)
ok("shim refuses PUT", call(f"{S}/bot{TOK}/getMe", "PUT", b"{}")[0] == 405)
ok("shim refuses DELETE", call(f"{S}/bot{TOK}/getMe", "DELETE")[0] == 405)
ok("shim file path without TG_FILE_GW -> 501", call(f"{S}/file/bot{TOK}/photos/a.jpg")[0] == 501)
ok("shim socket timeout set", tg_shim.ShimHandler.timeout and tg_shim.ShimHandler.timeout <= 60)
ok("shim GET via getMe ok", call(f"{S}/bot{TOK}/getMe")[0] == 200)
# slowloris: a short-timeout copy of the handler drops a client that never finishes its request line
class Quick(tg_shim.ShimHandler): timeout = 1; gateway_base = GW_BASE
qs = ThreadingHTTPServer(("127.0.0.1", 0), Quick); threading.Thread(target=qs.serve_forever, daemon=True).start()
c = socket.create_connection(("127.0.0.1", qs.server_port)); c.sendall(b"GET /health HTT"); c.settimeout(5)
try: closed = c.recv(10) == b""
except socket.timeout: closed = False
except ConnectionResetError: closed = True
c.close(); ok("idle half-sent request is dropped by socket timeout", closed)
open_shim = tg_shim.create_server("127.0.0.1", 0, gateway_base=GW_BASE, expected_token="")
threading.Thread(target=open_shim.serve_forever, daemon=True).start()
ok("shim without expected token still forwards", call(f"http://127.0.0.1:{open_shim.server_port}/bot0:any/getMe")[0] == 200)

# ---- push_server ------------------------------------------------------------
os.environ["TG_GW"] = GW_BASE; os.environ["OWNER_CHAT"] = "42"
import push_server as ps
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
def keypair():
    k = Ed25519PrivateKey.generate()
    return k, k.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()
pub_srv = ThreadingHTTPServer(("127.0.0.1", 0), ps.H); threading.Thread(target=pub_srv.serve_forever, daemon=True).start()
P = f"http://127.0.0.1:{pub_srv.server_port}"
ok("push handler has socket timeout", ps.H.timeout and ps.H.timeout <= 30)

def enroll(name, pubtxt):
    st, js = ps.handle_admin({"op": "enroll", "name": name}); code = js["url"].rsplit("/", 1)[1]
    ps.enroll_post(code, ("pub=" + urllib.parse.quote(pubtxt)).encode())
    tok = [t for t, c in ps.confirms.items() if c["name"] == name][-1]
    return tok
import urllib.parse
k1, pub1 = keypair()
tok = enroll("bot1", pub1); ps.confirm_post(tok)
ok("enroll+confirm active", ps.load_roster()["bot1"]["status"] == "active")

def push(key, name, payload, raw=None):
    body = raw if raw is not None else json.dumps(payload).encode()
    ts, nonce = str(int(time.time())), secrets.token_hex(8)
    sig = base64.b64encode(key.sign(f"{ts}\n{nonce}\n{hashlib.sha256(body).hexdigest()}".encode())).decode()
    return call(P + "/push", "POST", body, {"X-Push-Agent": name, "X-Push-Ts": ts, "X-Push-Nonce": nonce, "X-Push-Sig": sig,
                                           "Content-Type": "application/json"})
ok("push ok", push(k1, "bot1", {"kind": "fyi", "text": "hello"})[1].get("ok") is True)
for raw in (b"[]", b'"x"', b"123", b"null"):
    st, js = push(k1, "bot1", None, raw)
    ok("non-object JSON -> 400 invalid_args " + raw.decode(), st == 400 and js["error"]["code"] == "invalid_args")

# unidentified rejects are summarised, not logged one by one
def audit_lines():
    out = []
    for f in os.listdir(ps.DATA):
        if f.startswith("audit-"):
            out += [json.loads(l) for l in open(os.path.join(ps.DATA, f))]
    return out
before = len(audit_lines())
for _ in range(25): call(P + "/push", "POST", b"{}", {"X-Push-Agent": "ghost"})
after = audit_lines()
ok("25 unidentified rejects write at most 1 audit line", len(after) - before <= 1)
ok("unidentified rejects still answer 401", call(P + "/push", "POST", b"{}", {"X-Push-Agent": "ghost"})[0] == 401)

# re-enroll keeps current key active until confirm
k2, pub2 = keypair()
tok2 = enroll("bot1", pub2)
e = ps.load_roster()["bot1"]
ok("re-enroll leaves old key active", e["status"] == "active" and "pending" in e)
ok("old key still pushes during re-enroll", push(k1, "bot1", {"kind": "fyi", "text": "still me"})[1].get("ok") is True)
ok("new key not yet accepted", push(k2, "bot1", {"kind": "fyi", "text": "new"})[0] == 401)
st, page = ps.confirm_get(tok2)
ok("confirm page shows the new fingerprint", st == 200 and e["pending"]["fp"] in page)
ps.confirm_post(tok2)
e = ps.load_roster()["bot1"]
ok("after confirm new key active, pending cleared", e["status"] == "active" and "pending" not in e)
ok("new key pushes", push(k2, "bot1", {"kind": "fyi", "text": "new"})[1].get("ok") is True)
ok("old key refused after swap", push(k1, "bot1", {"kind": "fyi", "text": "old"})[0] == 401)

# owner-notification cap and dedup
sent_before = sum(1 for m, p_, b in seen if p_.endswith("/sendMessage"))
res = [push(k2, "bot1", {"kind": "blocked", "text": "same thing"})[1] for _ in range(3)]
ok("duplicate blocked notice sent once", sum(1 for m, p_, b in seen if p_.endswith("/sendMessage")) - sent_before == 1)
ok("duplicates still stored", all(r.get("ok") and r.get("stored") for r in res))
for i in range(10): push(k2, "bot1", {"kind": "question", "text": f"q{i}"})
notes = sum(1 for m, p_, b in seen if p_.endswith("/sendMessage")) - sent_before
ok(f"owner notices capped at {ps.NOTIFY_MAX} per window", notes == ps.NOTIFY_MAX)
recs = [json.loads(l) for f in os.listdir(ps.DATA) if not f.startswith(("audit-", "state")) and f.endswith(".jsonl")
        for l in open(os.path.join(ps.DATA, f))]
ok("suppressed notices recorded in archive", any(r.get("notify") == "suppressed_rate" for r in recs)
   and any(r.get("notify") == "suppressed_dup" for r in recs))

# session spool: every verified push is queued for Perch's own session (perch_pushbridge.py drains it)
sp = ps.SPOOL
files = sorted(f for f in os.listdir(sp) if f.endswith(".json"))
ok("verified pushes are queued for the session", len(files) == len(recs) and all(r.get("session") == "queued" for r in recs))
it = json.load(open(os.path.join(sp, files[0]), encoding="utf-8"))
ok("spool item holds id/agent/kind/text, file is 0600", it["agent"] == "bot1" and it["kind"] in ps.KINDS and it["text"]
   and oct(os.stat(os.path.join(sp, files[0])).st_mode & 0o777) == "0o600" and oct(os.stat(sp).st_mode & 0o777) == "0o700")
ok("refused pushes never reach the spool", not any(json.load(open(os.path.join(sp, f)))["text"] == "old" for f in files))
try:
    import perch_pushbridge as pbr
    ok("push_server's spool file names are the ones the bridge picks up", all(pbr._NAME_RE.match(f) for f in files))
except Exception as exc:
    print(f"SKIP bridge name check ({type(exc).__name__})")
for f in files: os.unlink(os.path.join(sp, f))
old_max = ps.SPOOL_MAX; ps.SPOOL_MAX = 1
push(k2, "bot1", {"kind": "fyi", "text": "one"}); st, js = push(k2, "bot1", {"kind": "fyi", "text": "two"})
ok("spool full: push still accepted and archived, not queued", st == 200 and js.get("stored")
   and len([f for f in os.listdir(sp) if f.endswith(".json")]) == 1)
ps.SPOOL_MAX = old_max
ps.SPOOL = ""
ok("spool can be switched off", push(k2, "bot1", {"kind": "fyi", "text": "three"})[1].get("ok") is True
   and len([f for f in os.listdir(sp) if f.endswith(".json")]) == 1)
ps.SPOOL = sp
ps.DIRECT_NOTIFY = False
sent_before = sum(1 for m, p_, b in seen if p_.endswith("/sendMessage"))
push(k2, "bot1", {"kind": "question", "text": "session only please"})
ok("PUSH_DIRECT_NOTIFY off: question goes to the session only", sum(1 for m, p_, b in seen if p_.endswith("/sendMessage")) == sent_before
   and any(json.load(open(os.path.join(sp, f)))["text"] == "session only please" for f in os.listdir(sp) if f.endswith(".json")))
ps.DIRECT_NOTIFY = True

# English owner/operator-facing text (the demo is judged in English)
import re as _re, subprocess, shutil
CJK = _re.compile(r"[\u3000-\u303f\u3400-\u9fff\uff00-\uffef]")
st, js = ps.handle_admin({"op": "enroll", "name": "eng1"})
msg_ = js.get("message", "")
ok("enroll result carries an English explanation with the link", js["url"] in msg_ and not CJK.search(msg_)
   and all(w in msg_ for w in ("What this is", "Why you got it", "What to do next", "PUBLIC key", "never paste",
                               "confirm you in Telegram", "push reports", "revoke", "eng1")))
ok("the agent-facing text names no lifetime value", not _re.search(r"\d+\s*(min|minute|second|s\b)", msg_.replace(js["url"], "")))
code_ = js["url"].rsplit("/", 1)[1]
pages = [ps.enroll_get(code_)[1], ps.enroll_get("nope")[1],
         ps.enroll_post(code_, ("pub=-----BEGIN " + "PRIVATE" + " KEY-----x").encode())[1], ps.enroll_post(code_, b"pub=garbage")[1]]
k3, pub3 = keypair()
sent_before = len(seen)
pages.append(ps.enroll_post(code_, ("pub=" + urllib.parse.quote(pub3)).encode())[1])
tg_texts = [json.loads(b).get("text", "") for m, p_, b in seen[sent_before:] if p_.endswith("/sendMessage")]
tok3 = [t for t, c in ps.confirms.items() if c["name"] == "eng1"][-1]
pages += [ps.confirm_get(tok3)[1], ps.confirm_get("nope")[1], ps.confirm_post(tok3)[1], ps.confirm_post("nope")[1]]
ok("Telegram confirmation notice is English and names the fingerprint", tg_texts and not any(CJK.search(t) for t in tg_texts)
   and "Fingerprint" in tg_texts[-1] and "Confirm" in tg_texts[-1])
ok("all enroll/confirm pages are English (no CJK)", all(not CJK.search(pg) for pg in pages))
ok("pages declare English and opt out of browser auto-translation", all('lang="en"' in pg and 'translate="no"' in pg
   and 'content="notranslate"' in pg for pg in pages))
ok("confirm page explains what confirming grants and has an English button",
   "Confirm this agent" in ps.confirm_get(tok3)[1] or "Confirm this agent" in pages[5])
ok("private-key refusal is explained in English", "PRIVATE key" in pages[2])
src = open(os.path.join(APP, "push_server.py"), encoding="utf-8").read()
ok("push_server source has no CJK left", not CJK.search(src))
kg = os.path.join(APP, "..", "client", "perch-keygen")
if shutil.which("openssl") and os.path.exists(kg):
    H = tempfile.mkdtemp()
    out = subprocess.run(["sh", kg, "fp1"], env={**os.environ, "HOME": H}, capture_output=True, text=True).stdout
    fp_cli = [l.split(": ", 1)[1] for l in out.splitlines() if l.startswith("Fingerprint: ")]
    fp_srv = ps.parse_pub(open(os.path.join(H, ".perch", "fp1.pub")).read())[1]
    ok("perch-keygen prints the same fingerprint the confirm page shows", fp_cli == [fp_srv] and not CJK.search(out))
else:
    print("SKIP keygen fingerprint check (no openssl or client dir)")

fails = [n for n, c in R if not c]
print(f"\n{len(R) - len(fails)}/{len(R)} PASS"); sys.exit(1 if fails else 0)
