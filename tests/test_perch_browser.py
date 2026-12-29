#!/usr/bin/env python3
"""Unit tests for perch_browser.py (v0.1.9 — includes rinrin's 4 pre-recording gate fixes)."""
import json
import os
import struct
import sys
import tempfile
from pathlib import Path

APP_DIR = os.environ.get("PERCH_APP_DIR")
if APP_DIR:
    sys.path.insert(0, APP_DIR)
else:
    here = Path(__file__).resolve().parent
    candidate_sprite = here.parent / "sprite"
    sys.path.insert(0, str(candidate_sprite if (candidate_sprite / "perch_browser.py").exists() else here.parent))

import perch_browser as pb

PASSED = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSED
    if not cond:
        raise AssertionError(f"FAIL {name}: {detail}")
    print(f"PASS {name}")
    PASSED += 1


def make_fake_png(w: int = 1280, h: int = 800) -> bytes:
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


class FakeBackend(pb.BrowserBackend):
    def __init__(self) -> None:
        self.url = "about:blank"
        self.title = ""
        self.mode = None
        self.elements = [
            {"role": "a", "name": "文档", "selector": '[data-perch-idx="1"]'},
            {"role": "input", "name": "搜索", "selector": '[data-perch-idx="2"]'},
            {"role": "input", "name": "密码", "selector": '[data-perch-idx="3"]'},
        ]
        self.identities = {
            '[data-perch-idx="1"]': {"role": "a", "name": "文档", "input_type": ""},
            '[data-perch-idx="2"]': {"role": "input", "name": "搜索", "input_type": "text"},
            '[data-perch-idx="3"]': {"role": "input", "name": "密码", "input_type": "password"},
        }
        self.body_text = "欢迎使用 Perch 浏览器工具（中文渲染正常）。"
        self.fail_next = None
        self.tabs = [{"index": 0, "url": "https://example.com", "title": "Example", "active": True}]

    def start(self, mode: str, profile_dir: str) -> None:
        if self.fail_next == "no_display":
            self.fail_next = None
            raise RuntimeError("NO_DISPLAY: no DISPLAY or Xvfb")
        self.mode = mode
        self.url = "about:blank"
        self.title = ""

    def close(self) -> None:
        pass

    def navigate(self, url: str, timeout_ms: int) -> dict[str, str]:
        if self.fail_next == "timeout":
            self.fail_next = None
            raise TimeoutError("Navigation timeout exceeded")
        self.url = url
        self.title = "Blocked Gate" if "blocked" in url else "中文测试页"
        if "blocked" in url:
            self.body_text = "Please verify you are human (CAPTCHA)"
        else:
            self.body_text = "欢迎使用 Perch 浏览器工具（中文渲染正常）。"
        self.tabs[0]["url"] = self.url
        self.tabs[0]["title"] = self.title
        return self.page_info()

    def page_info(self) -> dict[str, str]:
        return {"url": self.url, "title": self.title}

    def extract_elements(self, max_nodes: int):
        return self.elements[:max_nodes], self.body_text

    def element_identity(self, selector: str):
        return self.identities.get(selector)

    def click_selector(self, selector: str, timeout_ms: int) -> dict[str, str]:
        if self.fail_next == "timeout":
            self.fail_next = None
            raise TimeoutError("Click timeout")
        if self.fail_next == "crash":
            self.fail_next = None
            raise RuntimeError("connection reset")
        if selector == '[data-perch-idx="1"]':
            self.url = "https://example.com/docs"
            self.title = "Docs"
        return self.page_info()

    def click_at(self, x: float, y: float, timeout_ms: int) -> dict[str, str]:
        return self.page_info()

    def type_selector(self, selector: str, text: str, clear: bool, submit: bool, timeout_ms: int):
        ident = self.identities.get(selector, {})
        if submit:
            self.url = "https://example.com/search?q=" + text
        return {**self.page_info(), "is_password": ident.get("input_type") == "password", "value": text}

    def press_key(self, key: str, timeout_ms: int) -> dict[str, str]:
        return self.page_info()

    def scroll(self, direction: str, amount: int):
        return {"direction": direction, "url": self.url, "title": self.title}

    def wait_for(self, *, text, url_contains, selector, timeout_ms):
        if self.fail_next == "timeout":
            self.fail_next = None
            raise TimeoutError("wait timeout")
        return self.page_info()

    def screenshot(self, full_page: bool, timeout_ms: int) -> bytes:
        return make_fake_png(1280, 720)

    def tabs_list(self):
        return list(self.tabs)

    def tabs_switch(self, index: int):
        if index < 0 or index >= len(self.tabs):
            raise IndexError("out of range")
        return dict(self.tabs[index])

    def tabs_close(self, index):
        if index is not None and (index < 0 or index >= len(self.tabs)):
            raise IndexError("out of range")
        return {"closed": 0, "remaining": 1, **self.page_info()}


def assert_receipt_shape(r: dict) -> None:
    required = {"ok", "tool", "result", "checks", "error", "retry", "retry_after_s", "idem", "trace_id", "contract_version"}
    assert required.issubset(r.keys()), f"missing keys: {required - set(r.keys())}"
    assert r["retry"] in pb.VALID_RETRY
    assert r["contract_version"] == "0"
    assert "duration_ms" in r["result"], f"missing duration_ms in {r['tool']}"
    if not r["ok"]:
        assert r["error"]["code"] in pb.VALID_ERROR_CODES


def run_tests() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        fb = FakeBackend()
        ctrl = pb.BrowserController(backend=fb, profile_dir=f"{tmp}/profile", shots_dir=f"{tmp}/shots")

        # 1. URL validation & scheme deny
        r = ctrl.open("file:///etc/passwd")
        assert_receipt_shape(r)
        check("deny file:// scheme", not r["ok"] and r["error"]["code"] == "denied")

        r = ctrl.open("not-a-url")
        assert_receipt_shape(r)
        check("invalid url", not r["ok"] and r["error"]["code"] == "invalid_args")

        # 2. open & snapshot
        r = ctrl.open("https://example.com")
        assert_receipt_shape(r)
        check("open ok with duration_ms", r["ok"] and r["result"]["url"] == "https://example.com" and r["result"]["duration_ms"] >= 0)

        s1 = ctrl.snapshot()
        assert_receipt_shape(s1)
        check("snapshot gen=1 with refs", s1["ok"] and s1["result"]["gen"] == 1 and s1["result"]["elements"][0]["ref"] == "e1")

        # 3. type readback (normal + password redaction)
        t_ok = ctrl.type_text("e2", "hello", gen=1, submit=False)
        assert_receipt_shape(t_ok)
        check("type normal returns value_readback", t_ok["ok"] and t_ok["result"]["value_readback"] == "hello")

        t_pw = ctrl.type_text("e3", "s3cr3tpass", gen=1, submit=False)
        assert_receipt_shape(t_pw)
        check(
            "type password returns bool only (no plaintext)",
            t_pw["ok"]
            and t_pw["result"]["is_password"] is True
            and t_pw["result"]["value_matches"] is True
            and "s3cr3tpass" not in json.dumps(t_pw),
        )

        # 4. ref identity mismatch inside same gen -> stale_ref
        fb.identities['[data-perch-idx="1"]'] = {"role": "button", "name": "删除账号", "input_type": ""}
        c_mut = ctrl.click("e1", gen=1)
        assert_receipt_shape(c_mut)
        check(
            "ref identity mismatch -> stale_ref",
            not c_mut["ok"]
            and c_mut["error"]["detail"]["kind"] == "stale_ref"
            and c_mut["error"]["detail"].get("reason") == "identity_mismatch",
        )
        fb.identities['[data-perch-idx="1"]'] = {"role": "a", "name": "文档", "input_type": ""}

        # 5. stale_ref on wrong gen
        t_stale = ctrl.type_text("e2", "hello", gen=0)
        assert_receipt_shape(t_stale)
        check("stale_ref on old gen", not t_stale["ok"] and t_stale["error"]["detail"]["kind"] == "stale_ref" and t_stale["retry"] == "safe")

        # 6. mutating click unknown error -> retry=unknown
        fb.fail_next = "crash"
        c_err = ctrl.click("e1", gen=1)
        assert_receipt_shape(c_err)
        check("mutating upstream_error -> retry=unknown", not c_err["ok"] and c_err["retry"] == "unknown")

        # 7. screenshot bound to url+gen; click_at rejects stale shot
        ca_fail = ctrl.click_at(10, 20)
        check("click_at requires screenshot", not ca_fail["ok"] and ca_fail["error"]["code"] == "invalid_args")

        shot = ctrl.screenshot()
        assert_receipt_shape(shot)
        p = shot["result"]["path"]
        check(
            "screenshot path-only no inline bytes",
            shot["ok"] and os.path.exists(p) and shot["result"]["width"] == 1280 and shot["result"]["height"] == 720 and "data:image" not in json.dumps(shot),
        )
        check("click_at ok with matching url+gen", ctrl.click_at(10, 20)["ok"])

        # Navigate invalidates screenshot binding
        ctrl.click("e1", gen=1)
        check("click_at rejected after nav (stale shot)", not ctrl.click_at(10, 20)["ok"])

        # 8. snapshot budget truncation
        fb.body_text = "A" * 5000
        s2 = ctrl.snapshot(max_chars=1000)
        check("snapshot token budget truncates", s2["ok"] and s2["result"]["truncated"] and len(s2["result"]["text"]) == 1000)

        # 9. mode switch restores previous http/https url
        ctrl.open("https://example.com/keep")
        m_hd = ctrl.mode("headed")
        assert_receipt_shape(m_hd)
        check(
            "mode switch restores prev_url",
            m_hd["ok"]
            and m_hd["result"]["mode"] == "headed"
            and m_hd["result"]["restored_url"] is True
            and m_hd["result"]["url"] == "https://example.com/keep"
            and m_hd["result"]["refs_invalidated"] is True,
        )

        # 10. blocked gate detection
        b1 = ctrl.open("https://blocked.example.com")
        check("blocked headed -> needs_user next=stop", not b1["ok"] and b1["error"]["code"] == "needs_user" and b1["error"]["detail"]["next"] == "stop")
        ctrl.mode("headless")
        b2 = ctrl.open("https://blocked.example.com")
        check("blocked headless -> denied next=headed", not b2["ok"] and b2["error"]["code"] == "denied" and b2["error"]["detail"]["next"] == "headed")

        # 11. wait_timeout & action_timeout mapping
        fb.fail_next = "timeout"
        wt = ctrl.wait_for(text="ready")
        check("wait_timeout maps properly", not wt["ok"] and wt["error"]["detail"]["kind"] == "wait_timeout" and wt["retry"] == "safe")

        fb.fail_next = "timeout"
        ot = ctrl.open("https://example.com")
        check("action_timeout maps to timeout_unknown", not ot["ok"] and ot["error"]["code"] == "timeout_unknown" and ot["retry"] == "unknown")

        # 12. tabs, press, scroll, status, no_display
        check("tabs list ok", ctrl.tabs("list")["ok"])
        check("tabs out of range -> no_match", not ctrl.tabs("switch", index=99)["ok"])
        check("press ok", ctrl.press("Enter")["ok"])
        shot2 = ctrl.screenshot()
        check("scroll ok", ctrl.scroll("down", 300)["ok"])
        check("click_at rejected after scroll (stale shot)", not ctrl.click_at(10, 20)["ok"])
        check("scroll bad dir", not ctrl.scroll("sideways")["ok"])
        check("mode status ok (no local path leak)", ctrl.mode("status")["ok"] and "profile_dir" not in ctrl.mode("status")["result"])

        fb.mode = None
        fb.fail_next = "no_display"
        ctrl._started = False
        check("no display -> needs_user", not ctrl.mode("headed")["ok"])

    print(f"\n{PASSED}/{PASSED} PASS")


def run_v010_tests() -> None:
    """v0.1.10 candidate: SSRF guard, ref identity hardening, click_at full-page, captcha regex."""
    for u in ["http://127.0.0.1:8083/admin", "http://localhost:8090/bot0/getMe", "http://[::1]/", "http://169.254.169.254/latest/meta-data/",
              "http://10.0.0.5/", "http://192.168.1.1/", "http://172.16.0.1/", "http://0.0.0.0:8082/", "http://2130706433/",
              "http://[::ffff:127.0.0.1]/", "http://sprite.internal/v1/gateway/list", "http://metadata.google.internal/",
              "http://100.64.0.1/", "http://[fd00::1]/", "http://[fe80::1]/"]:
        ok, why = pb.validate_url(u)
        check("ssrf denied " + u, not ok and "not allowed" in why, why)
    check("public ip allowed", pb.validate_url("https://1.1.1.1/")[0])
    check("route guard passes data:", pb.url_blocked("data:text/html,hi") is None)
    check("route guard blocks loopback subresource", pb.url_blocked("http://127.0.0.1:8083/admin") is not None)
    check("route guard blocks ftp", pb.url_blocked("ftp://example.com/") is not None)
    os.environ["PERCH_BROWSER_ALLOW_PRIVATE"] = "1"
    check("allow-private env lifts guard for local tests", pb.validate_url("http://127.0.0.1:9/")[0])
    del os.environ["PERCH_BROWSER_ALLOW_PRIVATE"]

    check("article mentioning captcha in body not flagged", not pb.detect_blocked("Blog", "This post explains how a captcha script loads"))
    check("privacy footer mentioning reCAPTCHA not flagged", not pb.detect_blocked("Contact us", "This site is protected by reCAPTCHA and the Google Privacy Policy applies."))
    check("captcha settings doc not flagged", not pb.detect_blocked("Admin guide", "Turn captcha on or off in Settings > Security."))
    check("captcha in title flagged", pb.detect_blocked("reCAPTCHA check", ""))
    check("solve the captcha flagged", pb.detect_blocked("Login", "Please solve the captcha to continue"))
    check("not a robot flagged", pb.detect_blocked("Sign in", "Confirm you're not a robot"))

    with tempfile.TemporaryDirectory() as tmp:
        fb = FakeBackend()
        for sel, ident in fb.identities.items():
            ident["sig"] = "input|text|q||||" if sel.endswith('"2"]') else "x|" + sel
        for el in fb.elements:
            el["sig"] = fb.identities[el["selector"]]["sig"]
        ctrl = pb.BrowserController(backend=fb, profile_dir=f"{tmp}/p", shots_dir=f"{tmp}/s")
        ctrl.open("https://example.com"); ctrl.snapshot()
        check("type ok when sig matches", ctrl.type_text("e2", "a", gen=1)["ok"])
        fb.identities['[data-perch-idx="2"]'] = {"role": "input", "name": "预填的旧值", "input_type": "text", "sig": "input|text|q||||"}
        check("prefilled/changed value does not kill type (identity is sig, not value)", ctrl.type_text("e2", "b", gen=1)["ok"])
        check("second type into same ref still ok", ctrl.type_text("e2", "c", gen=1, clear=False)["ok"])
        fb.identities['[data-perch-idx="2"]'] = {"role": "input", "name": "搜索", "input_type": "password", "sig": "input|password|pw||||"}
        r = ctrl.type_text("e2", "a", gen=1)
        check("type refuses when element identity (sig) changed", not r["ok"] and r["error"]["detail"].get("reason") == "identity_mismatch")
        fb.identities['[data-perch-idx="2"]'] = {"role": "input", "name": "搜索", "input_type": "text", "sig": "input|text|q||||", "count": 2}
        r = ctrl.type_text("e2", "a", gen=1)
        check("duplicate selector match refused", not r["ok"] and r["error"]["detail"].get("reason") == "identity_mismatch")
        fb.identities['[data-perch-idx="2"]'].pop("count")
        ctrl.screenshot(full_page=True)
        check("click_at refuses after full-page screenshot", not ctrl.click_at(5, 5)["ok"])
        ctrl.screenshot(full_page=False)
        check("click_at ok after viewport screenshot", ctrl.click_at(5, 5)["ok"])
    # route-guard cache: per instance, expires after ROUTE_TTL_S
    class _Req:
        def __init__(self, url): self.url = url
    class _Route:
        def __init__(self, url): self.request = _Req(url); self.result = None
        def abort(self, *_): self.result = "abort"
        def continue_(self): self.result = "continue"
    be = pb.PlaywrightBackend()
    verdicts = iter([None, "host now resolves to non-public address"])
    real = pb.url_blocked
    pb.url_blocked = lambda u: next(verdicts)
    try:
        r1 = _Route("https://flip.example/a"); be._guard_route(r1)
        r2 = _Route("https://flip.example/b"); be._guard_route(r2)
        check("route cache reuses fresh verdict", r1.result == "continue" and r2.result == "continue")
        key = next(iter(be._route_cache))
        be._route_cache[key] = (be._route_cache[key][0] - be.ROUTE_TTL_S - 1, None)
        r3 = _Route("https://flip.example/c"); be._guard_route(r3)
        check("route cache re-checks after TTL (rebinding to private is caught)", r3.result == "abort")
        check("route cache is per instance", "_route_cache" not in vars(pb.PlaywrightBackend))
    finally:
        pb.url_blocked = real
    print("v0.1.10 browser checks PASS")


def run_real_browser_tests() -> None:
    """Real Chromium (skipped when Playwright/Chromium is absent): renumbering and stable identity on live DOM.
    Uses data: pages only, so it needs no network."""
    try:
        b = pb.PlaywrightBackend(); b.start("headless", tempfile.mkdtemp())
    except Exception as exc:
        print(f"SKIP real browser tests ({str(exc)[:60]})"); return
    try:
        b.navigate("data:text/html,<input name='q' placeholder='search' value='prefilled'><button>A</button><button>A</button>", 15000)
        items, _ = b.extract_elements(50)
        b.page.evaluate("document.body.insertAdjacentHTML('afterbegin','<button>NEW</button>')")
        items2, _ = b.extract_elements(50)
        counts = [b.page.locator(i["selector"]).count() for i in items2]
        check("real: every selector hits exactly one element after renumbering", counts == [1] * len(items2), str(counts))
        check("real: old-snapshot selectors hit nothing", all(b.page.locator(i["selector"]).count() == 0 for i in items))
        check("real: no stale idx attributes left", b.page.locator("[data-perch-idx]").count() == len(items2))
        inp = next(i for i in items2 if i["role"] == "input")
        before = b.element_identity(inp["selector"])
        b.type_selector(inp["selector"], "hello", True, False, 5000)
        after = b.element_identity(inp["selector"])
        check("real: input identity sig ignores value (prefilled -> typed)", before["sig"] == after["sig"] == inp["sig"] and before["name"] != after["name"])
        ctrl = pb.BrowserController(backend=b, profile_dir=tempfile.mkdtemp(), shots_dir=tempfile.mkdtemp())
        ctrl._started = True
        snap = ctrl.snapshot()
        ref = next(e["ref"] for e in snap["result"]["elements"] if e["role"] == "input")
        check("real: type into prefilled input ok", ctrl.type_text(ref, "first", gen=snap["result"]["gen"])["ok"])
        check("real: click on the same input after its value changed is not refused", ctrl.click(ref, gen=snap["result"]["gen"])["ok"])
        check("real: identity sig uses stable attrs", "q" in inp["sig"] and "search" in inp["sig"] and "prefilled" not in inp["sig"])
        items3, _ = b.extract_elements(50)
        dup = next(i for i in items3 if i["name"] == "NEW")
        b.page.evaluate("const x=document.querySelector('button'); x.parentNode.appendChild(x.cloneNode(true))")
        check("real: cloned element makes identity count 2 (refused by _check_ref)", b.element_identity(dup["selector"])["count"] == 2)
    finally:
        b.close()


if __name__ == "__main__":
    run_tests()
    run_v010_tests()
    run_real_browser_tests()
