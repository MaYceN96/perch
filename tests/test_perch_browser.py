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


if __name__ == "__main__":
    run_tests()
