#!/usr/bin/env python3
"""Perch browser tool — stdio MCP server matching the v0.1 tool-call contract.

Design goals:
- Zero nanobot kernel changes: registered under tools.mcpServers.browser (stdio MCP).
- Single Chromium binary, shared persistent profile (headless default; headed/Xvfb on escalation).
- Accessibility/interactive-element snapshot with monotonic ref generation (e1, e2, ...) + identity check.
- Unified receipt shape, 7 error codes, browser detail.kind refinements, retry in {no,safe,after,unknown}.
- Screenshots return local file path + dimensions + byte size only (never inline image bytes).
- Browser process holds no API keys or secrets.

Run standalone:
  PERCH_BROWSER_PROFILE=/home/sprite/data/browser/profile \
  PERCH_BROWSER_SHOTS=/home/sprite/data/browser/shots \
  python perch_browser.py
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONTRACT_VERSION = "0"
VALID_ERROR_CODES = {
    "invalid_args",
    "denied",
    "not_found",
    "rate_limited",
    "upstream_error",
    "timeout_unknown",
    "needs_user",
}
VALID_RETRY = {"no", "safe", "after", "unknown"}
ALLOWED_SCHEMES = {"http", "https"}
VALUE_ROLES = {"input", "textarea", "select", "textbox", "combobox", "searchbox"}
DEFAULT_MAX_NODES = 120
DEFAULT_MAX_CHARS = 12000
BLOCK_PATTERNS = (
    re.compile(r"verify you are human", re.I),
    re.compile(r"checking your browser", re.I),
    re.compile(r"attention required.*cloudflare", re.I),
    re.compile(r"(complete|solve|enter|pass) (the |this )?(re|h)?captcha", re.I),
    re.compile(r"(confirm|prove) (that )?you'?re not a robot|i'?m not a robot", re.I),
    re.compile(r"just a moment\.\.\.", re.I),
    re.compile(r"unusual traffic", re.I),
)
# A bare "captcha" only counts in the page title: in body text it shows up on ordinary pages
# (articles about captchas, login forms with an optional captcha script).
TITLE_ONLY_PATTERNS = (re.compile(r"\b(re|h)?captcha\b", re.I),)

# ---- SSRF guard ------------------------------------------------------------
# The agent may be steered by page or message content, so the browser never reaches the Sprite itself,
# its private network, or cloud metadata. PERCH_BROWSER_ALLOW_PRIVATE=1 lifts this for local testing only.
BLOCKED_HOSTNAMES = re.compile(r"(^|\.)(localhost|internal|local|localdomain|home\.arpa)$|^metadata(\.|$)", re.I)


def _ip_blocked(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast
            or ip.is_unspecified or not ip.is_global)


def host_blocked(host: str | None) -> str | None:
    """Return why a host is off limits, or None. Resolves names; an unresolvable name is allowed
    (the browser cannot reach it either) — the route guard re-checks every request at load time."""
    if os.environ.get("PERCH_BROWSER_ALLOW_PRIVATE") == "1":
        return None
    h = (host or "").strip().strip("[]").rstrip(".").lower()
    if not h:
        return "empty host"
    if BLOCKED_HOSTNAMES.search(h):
        return f"host '{h}' is internal"
    try:
        infos = socket.getaddrinfo(h, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        try:
            ip = ipaddress.ip_address(h)
        except ValueError:
            return None
        return f"address {ip} is not public" if _ip_blocked(ip) else None
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
        except ValueError:
            continue
        if _ip_blocked(ip):
            return f"host '{h}' resolves to non-public address {ip}"
    return None


def url_blocked(url: str) -> str | None:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return "unparseable url"
    if parsed.scheme in ("data", "blob", "about"):
        return None  # in-page resources, no network
    if parsed.scheme not in ALLOWED_SCHEMES:
        return f"scheme '{parsed.scheme}' is not allowed"
    return host_blocked(parsed.hostname)


def _trace_id() -> str:
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    return f"t_{ts}_{secrets.token_hex(2)}"


def _idem_id(idem: str | None = None) -> str:
    return idem or f"i_{secrets.token_hex(6)}"


def make_receipt(
    tool: str,
    *,
    ok: bool,
    result: dict[str, Any] | None = None,
    checks: list[dict[str, str]] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    error_detail: dict[str, Any] | None = None,
    retry: str = "no",
    retry_after_s: float | None = None,
    idem: str | None = None,
    duration_ms: int | None = None,
) -> dict[str, Any]:
    if retry not in VALID_RETRY:
        raise ValueError(f"invalid retry value: {retry}")
    res = dict(result or {})
    if duration_ms is not None and "duration_ms" not in res:
        res["duration_ms"] = int(duration_ms)
    err = None
    if not ok:
        code = error_code or "upstream_error"
        if code not in VALID_ERROR_CODES:
            raise ValueError(f"invalid error code: {code}")
        err = {"code": code, "message": error_message or code, "detail": error_detail or {}}
    return {
        "ok": ok,
        "tool": tool,
        "result": res,
        "checks": checks or ([{"name": "observed", "status": "pass"}] if ok else [{"name": "observed", "status": "fail"}]),
        "error": err,
        "retry": retry,
        "retry_after_s": retry_after_s,
        "idem": _idem_id(idem),
        "trace_id": _trace_id(),
        "contract_version": CONTRACT_VERSION,
    }


def _elapsed_ms(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


def validate_url(url: str) -> tuple[bool, str]:
    if not isinstance(url, str) or not url.strip():
        return False, "url must be a non-empty string"
    raw = url.strip()
    parsed = urllib.parse.urlparse(raw)
    if not parsed.scheme:
        return False, "url must include scheme (http:// or https://)"
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        return False, f"scheme '{parsed.scheme}' is not allowed (only http/https)"
    if not parsed.netloc:
        return False, "url must include a host"
    why = host_blocked(parsed.hostname)
    if why:
        return False, f"{why}: not allowed (the browser only opens public sites)"
    return True, raw


def detect_blocked(title: str, snippet: str) -> bool:
    blob = f"{title}\n{snippet}"
    return any(p.search(blob) for p in BLOCK_PATTERNS) or any(p.search(title or "") for p in TITLE_ONLY_PATTERNS)


def png_dimensions(data: bytes) -> tuple[int | None, int | None]:
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w = int.from_bytes(data[16:20], "big")
        h = int.from_bytes(data[20:24], "big")
        return w, h
    return None, None


@dataclass
class RefEntry:
    ref: str
    gen: int
    role: str
    name: str
    selector: str
    url: str
    sig: str | None = None  # stable identity (tag/type/name/id/aria-label/placeholder), independent of typed value


@dataclass
class BrowserState:
    mode: str = "headless"  # headless | headed
    gen: int = 0
    current_url: str = ""
    current_title: str = ""
    refs: dict[str, RefEntry] = field(default_factory=dict)
    last_shot_path: str | None = None
    last_shot_url: str | None = None
    last_shot_gen: int | None = None
    last_shot_full: bool = False
    last_shot_ts: float = 0.0
    boot_ts: float = field(default_factory=time.time)

    def invalidate_refs(self, *, clear_shot: bool = True) -> None:
        self.refs.clear()
        if clear_shot:
            self.last_shot_url = None
            self.last_shot_gen = None


class BrowserBackend:
    """Abstract browser driver backend (Playwright implementation + fake for tests)."""

    def start(self, mode: str, profile_dir: str) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def close(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def navigate(self, url: str, timeout_ms: int) -> dict[str, str]:
        raise NotImplementedError

    def page_info(self) -> dict[str, str]:
        raise NotImplementedError

    def extract_elements(self, max_nodes: int) -> tuple[list[dict[str, str]], str]:
        raise NotImplementedError

    def element_identity(self, selector: str) -> dict[str, str] | None:
        """Return {'role': ..., 'name': ..., 'input_type': ...} or None if missing."""
        raise NotImplementedError

    def click_selector(self, selector: str, timeout_ms: int) -> dict[str, str]:
        raise NotImplementedError

    def click_at(self, x: float, y: float, timeout_ms: int) -> dict[str, str]:
        raise NotImplementedError

    def type_selector(self, selector: str, text: str, clear: bool, submit: bool, timeout_ms: int) -> dict[str, Any]:
        """Must return {'url', 'title', 'is_password', 'value'}."""
        raise NotImplementedError

    def press_key(self, key: str, timeout_ms: int) -> dict[str, str]:
        raise NotImplementedError

    def scroll(self, direction: str, amount: int) -> dict[str, Any]:
        raise NotImplementedError

    def wait_for(self, *, text: str | None, url_contains: str | None, selector: str | None, timeout_ms: int) -> dict[str, str]:
        raise NotImplementedError

    def screenshot(self, full_page: bool, timeout_ms: int) -> bytes:
        raise NotImplementedError

    def tabs_list(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    def tabs_switch(self, index: int) -> dict[str, Any]:
        raise NotImplementedError

    def tabs_close(self, index: int | None) -> dict[str, Any]:
        raise NotImplementedError


class PlaywrightBackend(BrowserBackend):
    """Lazy Playwright Chromium backend using a single persistent profile directory."""

    def __init__(self) -> None:
        self._pw = None
        self._ctx = None
        self._page = None
        self._mode: str | None = None
        self._xvfb: subprocess.Popen | None = None

    def _ensure_display(self) -> str | None:
        disp = os.environ.get("DISPLAY")
        if disp:
            return disp
        xvfb = shutil.which("Xvfb")
        if not xvfb:
            return None
        display_num = ":99"
        self._xvfb = subprocess.Popen(
            [xvfb, display_num, "-screen", "0", "1280x800x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.5)
        os.environ["DISPLAY"] = display_num
        return display_num

    def start(self, mode: str, profile_dir: str) -> None:
        if self._ctx is not None and self._mode == mode:
            return
        self.close()
        if mode == "headed" and not self._ensure_display():
            raise RuntimeError("NO_DISPLAY: headed mode requires DISPLAY or Xvfb")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError("NO_PLAYWRIGHT: install playwright and chromium in venv") from exc

        Path(profile_dir).mkdir(parents=True, exist_ok=True)
        self._pw = sync_playwright().start()
        args = ["--disable-dev-shm-usage", "--lang=zh-CN"]
        self._ctx = self._pw.chromium.launch_persistent_context(
            user_data_dir=profile_dir,
            headless=(mode == "headless"),
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            viewport={"width": 1280, "height": 800},
            args=args,
        )
        self._ctx.route("**/*", self._guard_route)
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        self._mode = mode

    ROUTE_TTL_S = 60.0

    def _guard_route(self, route) -> None:
        """Every request (redirect hops, subresources, popups) passes the same SSRF check as browser.open.
        Verdicts are cached per host for ROUTE_TTL_S only, so a name that later resolves to a private
        address is re-checked within a minute rather than trusted for the life of the process."""
        url = route.request.url
        try:
            parts = urllib.parse.urlsplit(url)
            host = parts.hostname or ""
        except ValueError:
            parts, host = None, ""
        cache = self.__dict__.setdefault("_route_cache", {})
        key = ((parts.scheme if parts else ""), host) if host else ("", url[:16])
        t = time.monotonic()
        hit = cache.get(key)
        if hit is None or t - hit[0] > self.ROUTE_TTL_S:
            if len(cache) > 512:
                cache.clear()
            hit = (t, url_blocked(url))
            cache[key] = hit
        if hit[1]:
            route.abort("blockedbyclient")
        else:
            route.continue_()

    def close(self) -> None:
        if self._ctx is not None:
            try:
                self._ctx.close()
            except Exception:
                pass
            self._ctx = None
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None
        if self._xvfb is not None:
            try:
                self._xvfb.terminate()
                self._xvfb.wait(timeout=3)
            except Exception:
                pass
            self._xvfb = None
        self._page = None
        self._mode = None

    @property
    def page(self):
        if self._page is None:
            raise RuntimeError("browser not started")
        return self._page

    def navigate(self, url: str, timeout_ms: int) -> dict[str, str]:
        self.page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        return self.page_info()

    def page_info(self) -> dict[str, str]:
        return {"url": self.page.url, "title": self.page.title()}

    def extract_elements(self, max_nodes: int) -> tuple[list[dict[str, str]], str]:
        js = """(maxNodes) => {
            const sel = 'a,button,input,textarea,select,[role="button"],[role="link"],[role="textbox"],[contenteditable="true"]';
            for (const old of document.querySelectorAll('[data-perch-idx]')) old.removeAttribute('data-perch-idx');
            const tok = Math.random().toString(36).slice(2, 8);
            const sigOf = (el) => [el.tagName.toLowerCase(), (el.getAttribute('type') || '').toLowerCase(), el.getAttribute('name') || '',
                el.id || '', el.getAttribute('aria-label') || '', el.getAttribute('placeholder') || '', el.getAttribute('role') || ''].join('|');
            const nodes = Array.from(document.querySelectorAll(sel));
            const out = [];
            let idx = 0;
            for (const el of nodes) {
                const rect = el.getBoundingClientRect();
                if (rect.width === 0 && rect.height === 0) continue;
                idx += 1;
                const v = `${tok}-${idx}`;
                el.setAttribute('data-perch-idx', v);
                const role = el.getAttribute('role') || el.tagName.toLowerCase();
                const name = (el.getAttribute('aria-label') || el.innerText || el.value || el.placeholder || '').trim().replace(/\\s+/g, ' ').slice(0, 100);
                out.push({role, name, sig: sigOf(el), selector: `[data-perch-idx="${v}"]`});
                if (out.length >= maxNodes) break;
            }
            const text = (document.body ? document.body.innerText : '').trim().replace(/\\s+/g, ' ').slice(0, 12000);
            return {items: out, text};
        }"""
        data = self.page.evaluate(js, max_nodes)
        return data["items"], data["text"]

    def element_identity(self, selector: str) -> dict[str, str] | None:
        js = """(sel) => {
            const el = document.querySelector(sel);
            if (!el) return null;
            const role = el.getAttribute('role') || el.tagName.toLowerCase();
            const name = (el.getAttribute('aria-label') || el.innerText || el.value || el.placeholder || '').trim().replace(/\\s+/g, ' ').slice(0, 100);
            const input_type = (el.getAttribute('type') || '').toLowerCase();
            const sig = [el.tagName.toLowerCase(), input_type, el.getAttribute('name') || '', el.id || '',
                el.getAttribute('aria-label') || '', el.getAttribute('placeholder') || '', el.getAttribute('role') || ''].join('|');
            const count = document.querySelectorAll(sel).length;
            return {role, name, input_type, sig, count};
        }"""
        return self.page.evaluate(js, selector)

    def click_selector(self, selector: str, timeout_ms: int) -> dict[str, str]:
        self.page.locator(selector).first.click(timeout=timeout_ms)
        return self.page_info()

    def click_at(self, x: float, y: float, timeout_ms: int) -> dict[str, str]:
        self.page.mouse.click(x, y)
        return self.page_info()

    def type_selector(self, selector: str, text: str, clear: bool, submit: bool, timeout_ms: int) -> dict[str, Any]:
        loc = self.page.locator(selector).first
        ident = self.element_identity(selector) or {}
        is_pw = ident.get("input_type") == "password"
        if clear:
            loc.fill(text, timeout=timeout_ms)
        else:
            loc.type(text, timeout=timeout_ms)
        val_after = None
        if not submit:
            try:
                val_after = loc.input_value(timeout=2000)
            except Exception:
                try:
                    val_after = loc.inner_text(timeout=2000)
                except Exception:
                    val_after = None
        if submit:
            loc.press("Enter", timeout=timeout_ms)
        info = self.page_info()
        return {**info, "is_password": is_pw, "value": val_after}

    def press_key(self, key: str, timeout_ms: int) -> dict[str, str]:
        self.page.keyboard.press(key)
        return self.page_info()

    def scroll(self, direction: str, amount: int) -> dict[str, Any]:
        if direction == "top":
            self.page.evaluate("window.scrollTo(0, 0)")
        elif direction == "bottom":
            self.page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        elif direction == "up":
            self.page.evaluate(f"window.scrollBy(0, -{int(amount)})")
        else:
            self.page.evaluate(f"window.scrollBy(0, {int(amount)})")
        info = self.page_info()
        info["direction"] = direction
        return info

    def wait_for(self, *, text: str | None, url_contains: str | None, selector: str | None, timeout_ms: int) -> dict[str, str]:
        if selector:
            self.page.locator(selector).first.wait_for(state="visible", timeout=timeout_ms)
        elif text:
            self.page.get_by_text(text).first.wait_for(state="visible", timeout=timeout_ms)
        elif url_contains:
            self.page.wait_for_url(f"**/*{url_contains}*", timeout=timeout_ms)
        return self.page_info()

    def screenshot(self, full_page: bool, timeout_ms: int) -> bytes:
        return self.page.screenshot(full_page=full_page, timeout=timeout_ms, type="png")

    def tabs_list(self) -> list[dict[str, Any]]:
        out = []
        for i, p in enumerate(self._ctx.pages if self._ctx else []):
            out.append({"index": i, "url": p.url, "title": p.title(), "active": p is self._page})
        return out

    def tabs_switch(self, index: int) -> dict[str, Any]:
        pages = self._ctx.pages if self._ctx else []
        if index < 0 or index >= len(pages):
            raise IndexError(f"tab index {index} out of range")
        self._page = pages[index]
        self._page.bring_to_front()
        return {"index": index, **self.page_info()}

    def tabs_close(self, index: int | None) -> dict[str, Any]:
        pages = self._ctx.pages if self._ctx else []
        if not pages:
            raise IndexError("no open tabs")
        idx = pages.index(self._page) if index is None else index
        if idx < 0 or idx >= len(pages):
            raise IndexError(f"tab index {idx} out of range")
        pages[idx].close()
        remaining = self._ctx.pages if self._ctx else []
        self._page = remaining[0] if remaining else self._ctx.new_page()
        return {"closed": idx, "remaining": len(self._ctx.pages), **self.page_info()}


class BrowserController:
    """Contract-enforcing browser controller independent of MCP transport."""

    def __init__(
        self,
        backend: BrowserBackend | None = None,
        profile_dir: str | None = None,
        shots_dir: str | None = None,
    ) -> None:
        self.backend = backend or PlaywrightBackend()
        self.profile_dir = profile_dir or os.environ.get("PERCH_BROWSER_PROFILE", "/home/sprite/data/browser/profile")
        self.shots_dir = shots_dir or os.environ.get("PERCH_BROWSER_SHOTS", "/home/sprite/data/browser/shots")
        self.state = BrowserState()
        self._started = False

    def _ensure_started(self, mode: str | None = None) -> tuple[bool, dict[str, Any] | None]:
        target_mode = mode or self.state.mode
        if self._started and self.state.mode == target_mode:
            return True, None
        try:
            self.backend.start(target_mode, self.profile_dir)
            self.state.mode = target_mode
            self._started = True
            return True, None
        except RuntimeError as exc:
            msg = str(exc)
            if msg.startswith("NO_DISPLAY"):
                return False, make_receipt(
                    "browser.mode",
                    ok=False,
                    error_code="needs_user",
                    error_message=msg,
                    error_detail={"kind": "no_display"},
                    retry="no",
                )
            return False, make_receipt(
                "browser.mode",
                ok=False,
                error_code="upstream_error",
                error_message=msg,
                error_detail={"kind": "driver_unavailable"},
                retry="no",
            )

    def _map_exception(self, tool: str, exc: Exception, *, mutating: bool = False, t0: float | None = None) -> dict[str, Any]:
        msg = str(exc)
        low = msg.lower()
        dur = _elapsed_ms(t0) if t0 is not None else None
        if "timeout" in low:
            return make_receipt(
                tool,
                ok=False,
                error_code="timeout_unknown",
                error_message=msg[:240],
                error_detail={"kind": "action_timeout", "next": "resnapshot"},
                retry="unknown",
                duration_ms=dur,
            )
        if "no element" in low or "not found" in low or "detached" in low:
            return make_receipt(
                tool,
                ok=False,
                error_code="not_found",
                error_message=msg[:240],
                error_detail={"kind": "stale_ref", "next": "resnapshot"},
                retry="safe",
                duration_ms=dur,
            )
        return make_receipt(
            tool,
            ok=False,
            error_code="upstream_error",
            error_message=msg[:240],
            retry="unknown" if mutating else "safe",
            duration_ms=dur,
        )

    def _check_ref(self, tool: str, ref: str, gen: int | None, *, verify_identity: bool = True) -> tuple[RefEntry | None, dict[str, Any] | None]:
        if gen is not None and gen != self.state.gen:
            return None, make_receipt(
                tool,
                ok=False,
                error_code="not_found",
                error_message=f"stale snapshot gen {gen} (current {self.state.gen}); take a fresh snapshot",
                error_detail={"kind": "stale_ref", "next": "resnapshot", "expected_gen": self.state.gen, "got_gen": gen},
                retry="safe",
            )
        entry = self.state.refs.get(ref)
        if entry is None:
            return None, make_receipt(
                tool,
                ok=False,
                error_code="not_found",
                error_message=f"unknown or expired ref '{ref}'; take a fresh snapshot",
                error_detail={"kind": "stale_ref", "next": "resnapshot"},
                retry="safe",
            )
        if entry.gen != self.state.gen:
            return None, make_receipt(
                tool,
                ok=False,
                error_code="not_found",
                error_message=f"ref '{ref}' belongs to old gen {entry.gen} (current {self.state.gen})",
                error_detail={"kind": "stale_ref", "next": "resnapshot"},
                retry="safe",
            )
        if verify_identity and self._started:
            try:
                live = self.backend.element_identity(entry.selector)
            except Exception:
                live = None
            if live is None:
                return None, make_receipt(
                    tool,
                    ok=False,
                    error_code="not_found",
                    error_message=f"ref '{ref}' no longer exists in DOM; take a fresh snapshot",
                    error_detail={"kind": "stale_ref", "next": "resnapshot", "reason": "missing"},
                    retry="safe",
                )
            sig_changed = bool(entry.sig) and bool(live.get("sig")) and live.get("sig") != entry.sig
            dup = isinstance(live.get("count"), int) and live["count"] > 1
            # Display name and identity are separate: for value-bearing fields the display name is the current
            # value, so only the stable signature identifies them; for buttons/links the label is part of identity.
            value_field = entry.role in VALUE_ROLES
            name_changed = live.get("name", "") != entry.name and tool == "browser.click" and not value_field
            if dup or sig_changed or live.get("role") != entry.role or name_changed:
                return None, make_receipt(
                    tool,
                    ok=False,
                    error_code="not_found",
                    error_message=f"ref '{ref}' identity changed (expected {entry.role}:{entry.name!r}, got {live.get('role')}:{live.get('name','')!r}); take a fresh snapshot",
                    error_detail={"kind": "stale_ref", "next": "resnapshot", "reason": "identity_mismatch"},
                    retry="safe",
                )
        return entry, None

    def open(self, url: str, timeout_ms: int = 20000) -> dict[str, Any]:
        t0 = time.monotonic()
        ok_url, val = validate_url(url)
        if not ok_url:
            code = "denied" if "not allowed" in val else "invalid_args"
            return make_receipt("browser.open", ok=False, error_code=code, error_message=val, retry="no", duration_ms=_elapsed_ms(t0))
        started, err = self._ensure_started()
        if not started:
            err["tool"] = "browser.open"
            return err
        prev_url = self.state.current_url
        try:
            info = self.backend.navigate(val, timeout_ms)
            self.state.current_url = info.get("url", val)
            self.state.current_title = info.get("title", "")
            self.state.invalidate_refs(clear_shot=True)
            items, text = self.backend.extract_elements(DEFAULT_MAX_NODES)
            if detect_blocked(self.state.current_title, text[:800]):
                nxt = "headed" if self.state.mode == "headless" else "stop"
                code = "denied" if nxt == "headed" else "needs_user"
                return make_receipt(
                    "browser.open",
                    ok=False,
                    result={
                        "url": self.state.current_url,
                        "title": self.state.current_title,
                        "mode": self.state.mode,
                    },
                    error_code=code,
                    error_message="page appears blocked by verification/anti-bot gate",
                    error_detail={"kind": "site_blocked", "next": nxt},
                    retry="no",
                    duration_ms=_elapsed_ms(t0),
                )
            return make_receipt(
                "browser.open",
                ok=True,
                result={
                    "url": self.state.current_url,
                    "title": self.state.current_title,
                    "prev_url": prev_url,
                    "mode": self.state.mode,
                    "element_count": len(items),
                    "text_preview": text[:400],
                    "note": "call browser.snapshot for interactive refs before clicking/typing",
                },
                duration_ms=_elapsed_ms(t0),
            )
        except Exception as exc:
            return self._map_exception("browser.open", exc, mutating=False, t0=t0)

    def snapshot(self, max_nodes: int = DEFAULT_MAX_NODES, max_chars: int = DEFAULT_MAX_CHARS) -> dict[str, Any]:
        t0 = time.monotonic()
        started, err = self._ensure_started()
        if not started:
            err["tool"] = "browser.snapshot"
            return err
        try:
            info = self.backend.page_info()
            items, text = self.backend.extract_elements(max(1, min(int(max_nodes), 300)))
            self.state.gen += 1
            self.state.current_url = info.get("url", "")
            self.state.current_title = info.get("title", "")
            self.state.refs.clear()
            elements_out = []
            for idx, item in enumerate(items, start=1):
                ref = f"e{idx}"
                self.state.refs[ref] = RefEntry(
                    ref=ref,
                    gen=self.state.gen,
                    role=item.get("role", "element"),
                    name=item.get("name", ""),
                    selector=item.get("selector", ""),
                    url=self.state.current_url,
                    sig=item.get("sig"),
                )
                elements_out.append({"ref": ref, "role": item.get("role", ""), "name": item.get("name", "")})
            budget = max(500, min(int(max_chars), 24000))
            truncated = False
            if len(text) > budget:
                text = text[:budget]
                truncated = True
            blocked = detect_blocked(self.state.current_title, text[:800])
            if blocked:
                nxt = "headed" if self.state.mode == "headless" else "stop"
                return make_receipt(
                    "browser.snapshot",
                    ok=False,
                    result={
                        "gen": self.state.gen,
                        "url": self.state.current_url,
                        "title": self.state.current_title,
                        "mode": self.state.mode,
                    },
                    error_code="denied" if nxt == "headed" else "needs_user",
                    error_message="page appears blocked by verification/anti-bot gate",
                    error_detail={"kind": "site_blocked", "next": nxt},
                    retry="no",
                    duration_ms=_elapsed_ms(t0),
                )
            return make_receipt(
                "browser.snapshot",
                ok=True,
                result={
                    "gen": self.state.gen,
                    "url": self.state.current_url,
                    "title": self.state.current_title,
                    "mode": self.state.mode,
                    "elements": elements_out,
                    "text": text,
                    "truncated": truncated,
                    "observed_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
                duration_ms=_elapsed_ms(t0),
            )
        except Exception as exc:
            return self._map_exception("browser.snapshot", exc, mutating=False, t0=t0)

    def click(self, ref: str, gen: int | None = None, timeout_ms: int = 10000) -> dict[str, Any]:
        t0 = time.monotonic()
        entry, err = self._check_ref("browser.click", ref, gen, verify_identity=True)
        if err:
            err["result"]["duration_ms"] = _elapsed_ms(t0)
            return err
        prev_url = self.state.current_url
        prev_title = self.state.current_title
        try:
            info = self.backend.click_selector(entry.selector, timeout_ms)
            new_url = info.get("url", prev_url)
            new_title = info.get("title", prev_title)
            url_changed = new_url != prev_url
            self.state.current_url = new_url
            self.state.current_title = new_title
            if url_changed:
                self.state.invalidate_refs(clear_shot=True)
            return make_receipt(
                "browser.click",
                ok=True,
                result={
                    "ref": ref,
                    "url": new_url,
                    "title": new_title,
                    "url_changed": url_changed,
                    "title_changed": new_title != prev_title,
                    "refs_invalidated": url_changed,
                },
                duration_ms=_elapsed_ms(t0),
            )
        except Exception as exc:
            return self._map_exception("browser.click", exc, mutating=True, t0=t0)

    def click_at(self, x: float, y: float, timeout_ms: int = 10000) -> dict[str, Any]:
        t0 = time.monotonic()
        if (
            not self.state.last_shot_path
            or self.state.last_shot_url != self.state.current_url
            or self.state.last_shot_gen != self.state.gen
            or self.state.last_shot_full
        ):
            return make_receipt(
                "browser.click_at",
                ok=False,
                error_code="invalid_args",
                error_message="click_at requires a fresh viewport screenshot (full_page=false) taken on the current page and snapshot gen",
                error_detail={"kind": "screenshot_required", "next": "screenshot"},
                retry="no",
                duration_ms=_elapsed_ms(t0),
            )
        started, err = self._ensure_started()
        if not started:
            err["tool"] = "browser.click_at"
            return err
        prev_url = self.state.current_url
        try:
            info = self.backend.click_at(float(x), float(y), timeout_ms)
            new_url = info.get("url", prev_url)
            url_changed = new_url != prev_url
            self.state.current_url = new_url
            self.state.current_title = info.get("title", self.state.current_title)
            if url_changed:
                self.state.invalidate_refs(clear_shot=True)
            return make_receipt(
                "browser.click_at",
                ok=True,
                result={"x": x, "y": y, "url": new_url, "title": self.state.current_title, "url_changed": url_changed},
                duration_ms=_elapsed_ms(t0),
            )
        except Exception as exc:
            return self._map_exception("browser.click_at", exc, mutating=True, t0=t0)

    def type_text(
        self,
        ref: str,
        text: str,
        gen: int | None = None,
        clear: bool = True,
        submit: bool = False,
        timeout_ms: int = 10000,
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        entry, err = self._check_ref("browser.type", ref, gen, verify_identity=True)
        if err:
            err["result"]["duration_ms"] = _elapsed_ms(t0)
            return err
        prev_url = self.state.current_url
        try:
            info = self.backend.type_selector(entry.selector, text, clear, submit, timeout_ms)
            new_url = info.get("url", prev_url)
            url_changed = new_url != prev_url
            self.state.current_url = new_url
            self.state.current_title = info.get("title", self.state.current_title)
            if url_changed:
                self.state.invalidate_refs(clear_shot=True)
            res: dict[str, Any] = {
                "ref": ref,
                "chars": len(text),
                "submit": submit,
                "url": new_url,
                "title": self.state.current_title,
                "url_changed": url_changed,
            }
            is_pw = bool(info.get("is_password"))
            val_after = info.get("value")
            if is_pw:
                res["is_password"] = True
                if val_after is not None:
                    res["value_matches"] = (val_after == text) if clear else (text in val_after)
            elif val_after is not None:
                res["value_readback"] = str(val_after)[:400]
            return make_receipt("browser.type", ok=True, result=res, duration_ms=_elapsed_ms(t0))
        except Exception as exc:
            return self._map_exception("browser.type", exc, mutating=True, t0=t0)

    def press(self, key: str, timeout_ms: int = 5000) -> dict[str, Any]:
        t0 = time.monotonic()
        if not key or not isinstance(key, str):
            return make_receipt("browser.press", ok=False, error_code="invalid_args", error_message="key required", retry="no", duration_ms=_elapsed_ms(t0))
        started, err = self._ensure_started()
        if not started:
            err["tool"] = "browser.press"
            return err
        prev_url = self.state.current_url
        try:
            info = self.backend.press_key(key, timeout_ms)
            new_url = info.get("url", prev_url)
            url_changed = new_url != prev_url
            self.state.current_url = new_url
            self.state.current_title = info.get("title", self.state.current_title)
            if url_changed:
                self.state.invalidate_refs(clear_shot=True)
            return make_receipt("browser.press", ok=True, result={"key": key, "url": new_url, "url_changed": url_changed}, duration_ms=_elapsed_ms(t0))
        except Exception as exc:
            return self._map_exception("browser.press", exc, mutating=True, t0=t0)

    def scroll(self, direction: str = "down", amount: int = 600) -> dict[str, Any]:
        t0 = time.monotonic()
        if direction not in {"up", "down", "top", "bottom"}:
            return make_receipt("browser.scroll", ok=False, error_code="invalid_args", error_message="direction must be up|down|top|bottom", retry="no", duration_ms=_elapsed_ms(t0))
        started, err = self._ensure_started()
        if not started:
            err["tool"] = "browser.scroll"
            return err
        try:
            info = self.backend.scroll(direction, amount)
            self.state.last_shot_url = None
            self.state.last_shot_gen = None
            return make_receipt("browser.scroll", ok=True, result=info, duration_ms=_elapsed_ms(t0))
        except Exception as exc:
            return self._map_exception("browser.scroll", exc, mutating=False, t0=t0)

    def wait_for(
        self,
        text: str | None = None,
        url_contains: str | None = None,
        selector: str | None = None,
        timeout_ms: int = 10000,
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        if not any([text, url_contains, selector]):
            return make_receipt(
                "browser.wait_for",
                ok=False,
                error_code="invalid_args",
                error_message="provide one of text, url_contains, or selector",
                retry="no",
                duration_ms=_elapsed_ms(t0),
            )
        started, err = self._ensure_started()
        if not started:
            err["tool"] = "browser.wait_for"
            return err
        try:
            info = self.backend.wait_for(text=text, url_contains=url_contains, selector=selector, timeout_ms=timeout_ms)
            self.state.current_url = info.get("url", self.state.current_url)
            self.state.current_title = info.get("title", self.state.current_title)
            return make_receipt("browser.wait_for", ok=True, result=info, duration_ms=_elapsed_ms(t0))
        except Exception as exc:
            msg = str(exc)
            if "timeout" in msg.lower():
                return make_receipt(
                    "browser.wait_for",
                    ok=False,
                    error_code="not_found",
                    error_message=msg[:240],
                    error_detail={"kind": "wait_timeout"},
                    retry="safe",
                    duration_ms=_elapsed_ms(t0),
                )
            return self._map_exception("browser.wait_for", exc, mutating=False, t0=t0)

    def screenshot(self, full_page: bool = False, timeout_ms: int = 15000) -> dict[str, Any]:
        t0 = time.monotonic()
        started, err = self._ensure_started()
        if not started:
            err["tool"] = "browser.screenshot"
            return err
        try:
            data = self.backend.screenshot(full_page=full_page, timeout_ms=timeout_ms)
            Path(self.shots_dir).mkdir(parents=True, exist_ok=True)
            fname = f"shot_{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}_{secrets.token_hex(3)}.png"
            out_path = str(Path(self.shots_dir) / fname)
            with open(out_path, "wb") as f:
                f.write(data)
            w, h = png_dimensions(data)
            self.state.last_shot_path = out_path
            self.state.last_shot_url = self.state.current_url
            self.state.last_shot_gen = self.state.gen
            self.state.last_shot_full = bool(full_page)
            self.state.last_shot_ts = time.time()
            return make_receipt(
                "browser.screenshot",
                ok=True,
                result={
                    "path": out_path,
                    "bytes": len(data),
                    "width": w,
                    "height": h,
                    "sha256_prefix": hashlib.sha256(data).hexdigest()[:16],
                    "url": self.state.current_url,
                    "gen": self.state.gen,
                    "title": self.state.current_title,
                    "full_page": full_page,
                },
                duration_ms=_elapsed_ms(t0),
            )
        except Exception as exc:
            return self._map_exception("browser.screenshot", exc, mutating=False, t0=t0)

    def tabs(self, action: str = "list", index: int | None = None) -> dict[str, Any]:
        t0 = time.monotonic()
        if action not in {"list", "switch", "close"}:
            return make_receipt("browser.tabs", ok=False, error_code="invalid_args", error_message="action must be list|switch|close", retry="no", duration_ms=_elapsed_ms(t0))
        started, err = self._ensure_started()
        if not started:
            err["tool"] = "browser.tabs"
            return err
        try:
            if action == "list":
                return make_receipt("browser.tabs", ok=True, result={"tabs": self.backend.tabs_list()}, duration_ms=_elapsed_ms(t0))
            if action == "switch":
                if index is None:
                    return make_receipt("browser.tabs", ok=False, error_code="invalid_args", error_message="index required for switch", retry="no", duration_ms=_elapsed_ms(t0))
                info = self.backend.tabs_switch(int(index))
                self.state.invalidate_refs(clear_shot=True)
                self.state.current_url = info.get("url", self.state.current_url)
                self.state.current_title = info.get("title", self.state.current_title)
                return make_receipt("browser.tabs", ok=True, result=info, duration_ms=_elapsed_ms(t0))
            info = self.backend.tabs_close(None if index is None else int(index))
            self.state.invalidate_refs(clear_shot=True)
            self.state.current_url = info.get("url", self.state.current_url)
            self.state.current_title = info.get("title", self.state.current_title)
            return make_receipt("browser.tabs", ok=True, result=info, duration_ms=_elapsed_ms(t0))
        except IndexError as exc:
            return make_receipt("browser.tabs", ok=False, error_code="not_found", error_message=str(exc), error_detail={"kind": "no_match"}, retry="no", duration_ms=_elapsed_ms(t0))
        except Exception as exc:
            return self._map_exception("browser.tabs", exc, mutating=False, t0=t0)

    def mode(self, action: str = "status", timeout_ms: int = 20000) -> dict[str, Any]:
        t0 = time.monotonic()
        if action == "status":
            return make_receipt(
                "browser.mode",
                ok=True,
                result={
                    "mode": self.state.mode,
                    "started": self._started,
                    "gen": self.state.gen,
                    "url": self.state.current_url,
                },
                duration_ms=_elapsed_ms(t0),
            )
        if action not in {"headless", "headed"}:
            return make_receipt("browser.mode", ok=False, error_code="invalid_args", error_message="action must be status|headless|headed", retry="no", duration_ms=_elapsed_ms(t0))
        prev_url = self.state.current_url
        ok_start, err = self._ensure_started(mode=action)
        if not ok_start:
            return err
        self.state.invalidate_refs(clear_shot=True)
        restored = False
        url_after = ""
        title_after = ""
        ok_prev, safe_prev = validate_url(prev_url) if prev_url else (False, "")
        if ok_prev:
            try:
                info = self.backend.navigate(safe_prev, timeout_ms)
                url_after = info.get("url", safe_prev)
                title_after = info.get("title", "")
                self.state.current_url = url_after
                self.state.current_title = title_after
                restored = True
            except Exception:
                restored = False
        return make_receipt(
            "browser.mode",
            ok=True,
            result={
                "mode": self.state.mode,
                "refs_invalidated": True,
                "prev_url": prev_url,
                "restored_url": restored,
                "url": url_after,
                "title": title_after,
                "note": "take a fresh snapshot after switching modes",
            },
            duration_ms=_elapsed_ms(t0),
        )


def build_mcp_server(controller: BrowserController | None = None):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    try:
        from mcp.server.fastmcp import FastMCP
    except ModuleNotFoundError:
        from mcp.server.mcpserver import MCPServer as FastMCP

    ctrl = controller or BrowserController()
    # Playwright Sync API is thread-affine and forbids running inside an asyncio loop.
    # Run every controller method on one dedicated worker thread with no event loop.
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="perch-browser")

    async def _run(fn, *args, **kwargs) -> str:
        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(executor, lambda: fn(*args, **kwargs))
        return json.dumps(res, ensure_ascii=False)

    mcp = FastMCP("perch-browser")

    @mcp.tool()
    async def open(url: str, timeout_ms: int = 20000) -> str:
        """Open an http/https URL in the shared persistent browser profile."""
        return await _run(ctrl.open, url, timeout_ms=timeout_ms)

    @mcp.tool()
    async def snapshot(max_nodes: int = DEFAULT_MAX_NODES, max_chars: int = DEFAULT_MAX_CHARS) -> str:
        """Capture interactive elements with monotonic ref IDs (e1, e2, ...) and page text within token budget."""
        return await _run(ctrl.snapshot, max_nodes=max_nodes, max_chars=max_chars)

    @mcp.tool()
    async def click(ref: str, gen: int | None = None, timeout_ms: int = 10000) -> str:
        """Click an element by ref ID from the latest snapshot. Rejects stale or mutated refs with detail.kind=stale_ref."""
        return await _run(ctrl.click, ref=ref, gen=gen, timeout_ms=timeout_ms)

    @mcp.tool()
    async def click_at(x: float, y: float, timeout_ms: int = 10000) -> str:
        """Fallback coordinate click (requires a fresh screenshot on current URL and snapshot gen)."""
        return await _run(ctrl.click_at, x=x, y=y, timeout_ms=timeout_ms)

    @mcp.tool()
    async def type(ref: str, text: str, gen: int | None = None, clear: bool = True, submit: bool = False, timeout_ms: int = 10000) -> str:
        """Type text into an element by ref ID. Returns value_readback (or value_matches bool for password fields)."""
        return await _run(ctrl.type_text, ref=ref, text=text, gen=gen, clear=clear, submit=submit, timeout_ms=timeout_ms)

    @mcp.tool()
    async def press(key: str, timeout_ms: int = 5000) -> str:
        """Press a keyboard key (e.g. Enter, Escape, Tab)."""
        return await _run(ctrl.press, key=key, timeout_ms=timeout_ms)

    @mcp.tool()
    async def scroll(direction: str = "down", amount: int = 600) -> str:
        """Scroll page: direction in up|down|top|bottom."""
        return await _run(ctrl.scroll, direction=direction, amount=amount)

    @mcp.tool()
    async def wait_for(text: str | None = None, url_contains: str | None = None, selector: str | None = None, timeout_ms: int = 10000) -> str:
        """Wait for text, URL substring, or selector (selector is advanced usage)."""
        return await _run(ctrl.wait_for, text=text, url_contains=url_contains, selector=selector, timeout_ms=timeout_ms)

    @mcp.tool()
    async def screenshot(full_page: bool = False, timeout_ms: int = 15000) -> str:
        """Save a PNG screenshot locally and return its path, byte size, and dimensions (never inline image data)."""
        return await _run(ctrl.screenshot, full_page=full_page, timeout_ms=timeout_ms)

    @mcp.tool()
    async def tabs(action: str = "list", index: int | None = None) -> str:
        """Manage browser tabs: action in list|switch|close (uses tab index)."""
        return await _run(ctrl.tabs, action=action, index=index)

    @mcp.tool()
    async def mode(action: str = "status") -> str:
        """Query or switch browser mode (status|headless|headed), restoring the current http/https URL on switch."""
        return await _run(ctrl.mode, action=action)

    return mcp


def main() -> None:
    mcp = build_mcp_server()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
