"""Playwright-based API listener: launches a real Chromium window and captures
every request/response to the target host via the DevTools protocol.

No system/browser proxy, no certificate-trust dance, no separate process to
manage - one script, one window.

Setup (one-time):
    ..\\..\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt
    ..\\..\\.venv\\Scripts\\python.exe -m playwright install chromium

Run it:
    $env:LISTEN_TARGET_HOST = "kubestg1.teamsolutions.am"
    ..\\..\\.venv\\Scripts\\python.exe listen_with_playwright.py
    # optionally: ... listen_with_playwright.py --url https://kubestg1.teamsolutions.am/login

Optionally auto-login (so you only have to click through whatever you're
actually here to inspect, not type credentials every run) by also setting:
    $env:LISTEN_USERNAME = "test_admin_1"
    $env:LISTEN_PASSWORD = "Test12345"

A Chromium window opens at the target URL (already logged in, if the above
were set). Click through whatever flow you want captured - the 401s you'll
see before login (userFromSession, getAllUsers, get-active-extensions, ...)
are normal: the app fires those on every page load before it has a token,
logged-out or not. If something you click (e.g. an "Administration" button)
opens a new tab, it's automatically captured too - no extra setup needed,
just switch to it and keep clicking. Type "locators" at any point to open
the real Playwright Inspector on the most recently opened tab - use its
"Pick locator" tool or "Record" mode to get locators for whatever you're
looking at, same technique as ../playwright/interactive_dialer.py's
"locators" command. Type "end" and press Enter in this terminal when done
(a blank/accidental Enter is ignored, so it won't cut a capture short) - it
logs the session out for real (if it captured a login) and closes the
browser. Don't skip this: a session left dangling can leave the account's
WebRTC/SIP registration stuck, blocking that account from going AVAILABLE on
future runs until it's cleaned up.

Every matching HTTP call is appended to captured_traffic.jsonl, and every
websocket frame (the actual SIP signaling - runs on a different host than
the main app, e.g. webrtc-stg.teamsolutions.am, not kubestg1) is appended to
ws_traffic.jsonl.
"""

import argparse
import json
import os
import queue
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import sync_playwright

OUTPUT_FILE = Path(__file__).resolve().parent / "captured_traffic.jsonl"
WS_OUTPUT_FILE = Path(__file__).resolve().parent / "ws_traffic.jsonl"
DIAGNOSTICS_FILE = Path(__file__).resolve().parent / "browser_diagnostics.jsonl"

# Selectors ported from load_test.py / tests/pages/login_page.py - confirmed
# working against kubestg1.
_UPPER, _LOWER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"
USERNAME_XPATH = (
    "("
    f"//input[not(@type='hidden') and not(@type='password') and ("
    f"contains(translate(@placeholder, '{_UPPER}', '{_LOWER}'), 'user') or "
    f"contains(translate(@name, '{_UPPER}', '{_LOWER}'), 'user') or "
    f"contains(translate(@id, '{_UPPER}', '{_LOWER}'), 'user') or "
    f"contains(translate(@formcontrolname, '{_UPPER}', '{_LOWER}'), 'user')"
    ")] | (//form//input[not(@type='hidden') and not(@type='password')])[1]"
    ")[1]"
)
PASSWORD_XPATH = "(//input[@type='password'])[1]"
LOGIN_BUTTON_XPATH = (
    "//button[@type='submit' or "
    f"contains(translate(normalize-space(.), '{_UPPER}', '{_LOWER}'), 'login') or "
    f"contains(translate(normalize-space(.), '{_UPPER}', '{_LOWER}'), 'sign in')]"
)
NUMBER_INPUT_XPATH = "//input[@placeholder='Type or paste a number' or contains(@placeholder, 'number')]"

NOISE_HOSTS = {
    "www.msftncsi.com", "connectivitycheck.gstatic.com",
    "fonts.googleapis.com", "fonts.gstatic.com",
}
NOISE_EXTENSIONS = (
    ".js", ".css", ".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp",
    ".woff", ".woff2", ".ttf", ".ico", ".map",
)

DROP_REQUEST_HEADERS = {"cookie", "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform"}


def _is_noise(parsed) -> bool:
    if (parsed.hostname or "").lower() in NOISE_HOSTS:
        return True
    return parsed.path.lower().endswith(NOISE_EXTENSIONS)


def _truncate(text: str, limit: int = 20_000) -> str:
    if not text:
        return ""
    if len(text) > limit:
        return text[:limit] + f"...<truncated, {len(text)} total chars>"
    return text


def _write_diagnostic(event: str, **details):
    record = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "event": event,
        **details,
    }
    with DIAGNOSTICS_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default=None, help="Page to open (default: https://<LISTEN_TARGET_HOST>)")
    args = parser.parse_args()

    target_host = os.environ.get("LISTEN_TARGET_HOST", "").strip().lower()
    if not target_host:
        raise SystemExit(
            'Set $env:LISTEN_TARGET_HOST first, e.g.\n'
            '  $env:LISTEN_TARGET_HOST = "kubestg1.teamsolutions.am"'
        )
    if "://" in target_host or "/" in target_host:
        # LISTEN_TARGET_HOST should be a bare hostname (it's just used to
        # filter which requests get logged) - a full URL pasted in here by
        # mistake would otherwise get wrapped again into
        # "https://https://.../..." below and fail to resolve. Recover the
        # hostname and point out --url is what takes a full URL/path.
        fixed_host = (urlsplit(target_host if "://" in target_host else f"//{target_host}").hostname or "").lower()
        print(
            f"[listen] LISTEN_TARGET_HOST looks like a full URL ({target_host!r}) - "
            f"using just its host ({fixed_host!r}). Pass the full URL/path via --url instead."
        )
        target_host = fixed_host
    url = args.url or f"https://{target_host}"

    print(f"[listen] capturing traffic to host: {target_host}")
    print(f"[listen] writing to: {OUTPUT_FILE}")
    print(f"[listen] browser diagnostics: {DIAGNOSTICS_FILE}")

    # Attaching our own CDP debugger session is what made kubestg1's
    # admin-ui tab work (it was otherwise freezing on a `debugger;` trap) -
    # but Debugger.enable is also the ONLY reason a `debugger;` statement
    # does anything at all (with no client ever enabling that domain, it's
    # a pure no-op in V8). On a different app that's more sensitive to a
    # debugger being attached, our own session could be the thing causing
    # trouble instead of preventing it. Default on (kubestg1 still needs
    # it); set $env:LISTEN_DEBUGGER_BYPASS = "0" to test with it fully off.
    debugger_bypass_enabled = os.environ.get("LISTEN_DEBUGGER_BYPASS", "1").strip().lower() not in ("0", "false", "no")
    print(f"[listen] debugger bypass: {'on' if debugger_bypass_enabled else 'off'}")

    with sync_playwright() as p:
        # Without these, the softphone's WebRTC registration sits behind a
        # real "Allow microphone" prompt that never resolves - the account
        # logs in fine but can never actually go AVAILABLE. Same fix as
        # ../playwright/load_test.py.
        browser = p.chromium.launch(
            headless=False,
            args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"],
        )
        context = browser.new_context(ignore_https_errors=True, permissions=["microphone"])
        page = context.new_page()

        auth = {"token": None}

        def disable_debugger_traps(target_page):
            # Some apps plant a `debugger;` statement that only fires when a
            # real debugger/CDP session is attached (a common anti-tooling
            # trick) - since Playwright drives the browser via CDP, that can
            # freeze a tab's JS the moment it starts running, with zero
            # further network activity - looks exactly like a tab that
            # "isn't loading data" (confirmed for real: Chrome's own "paused
            # in another tab" banner showed up once). setSkipAllPauses alone
            # isn't enough - it can lose the race against a debugger
            # statement near the top of the page's very first script (3
            # sequential CDP round-trips - new session, Debugger.enable,
            # setSkipAllPauses - vs. that script starting almost instantly).
            # So on top of that, listen for "already paused" and resume
            # immediately every time - covers both a pause that already
            # happened before we finished attaching, and any later one.
            pause_count = {"n": 0}

            def on_paused(_event):
                pause_count["n"] += 1
                print(f"[listen] debugger paused (#{pause_count['n']} on this tab) - auto-resuming")
                cdp.send("Debugger.resume")

            try:
                cdp = context.new_cdp_session(target_page)
                cdp.on("Debugger.paused", on_paused)
                cdp.send("Debugger.enable")
                cdp.send("Debugger.setSkipAllPauses", {"skip": True})
                try:
                    cdp.send("Debugger.resume")  # in case it's already paused right now
                except Exception:
                    pass  # not currently paused - expected, harmless
                print(f"[listen] debugger traps disabled on: {target_page.url or '(not navigated yet)'}")
            except Exception as exc:
                print(f"[listen] couldn't disable debugger traps on this page: {exc}")

        # Clicking something like "Administration" that opens a new tab
        # (target="_blank"/window.open) creates a separate Page within this
        # same context - Playwright only reports "response"/"websocket" on
        # whichever Page you explicitly attached to, so without this, a new
        # tab's traffic would be invisible. attach() below is applied to
        # the first page and, via context.on("page", ...), to every tab
        # opened after it too.
        def attach(target_page):
            target_page.on("response", on_response)
            target_page.on("websocket", on_websocket)
            target_page.on("console", lambda message: on_console(target_page, message))
            target_page.on("pageerror", lambda error: on_page_error(target_page, error))
            target_page.on("requestfailed", lambda request: on_request_failed(target_page, request))
            target_page.on("framenavigated", lambda frame: on_frame_navigated(target_page, frame))
            target_page.on("domcontentloaded", lambda: on_page_lifecycle(target_page, "domcontentloaded"))
            target_page.on("load", lambda: on_page_lifecycle(target_page, "load"))
            target_page.on("crash", lambda: on_page_lifecycle(target_page, "crash"))
            if debugger_bypass_enabled:
                disable_debugger_traps(target_page)

        def on_console(target_page, message):
            if message.type not in ("error", "warning"):
                return
            location = message.location or {}
            _write_diagnostic(
                "console",
                page_url=target_page.url,
                level=message.type,
                text=_truncate(message.text, 5000),
                source_url=location.get("url", ""),
                line=location.get("lineNumber"),
                column=location.get("columnNumber"),
            )
            print(f"[listen][console {message.type}] {message.text[:500]}")

        def on_page_error(target_page, error):
            _write_diagnostic("pageerror", page_url=target_page.url, error=_truncate(str(error), 10000))
            print(f"[listen][pageerror] {str(error)[:1000]}")

        def on_request_failed(target_page, request):
            failure = request.failure
            _write_diagnostic(
                "requestfailed",
                page_url=target_page.url,
                method=request.method,
                resource_type=request.resource_type,
                url=request.url,
                failure=failure,
            )
            print(f"[listen][requestfailed] {request.resource_type} {request.url} - {failure}")

        def on_frame_navigated(target_page, frame):
            if frame == target_page.main_frame:
                _write_diagnostic("navigation", page_url=target_page.url, url=frame.url)
                print(f"[listen][navigation] {frame.url}")

        def on_page_lifecycle(target_page, event):
            _write_diagnostic(event, page_url=target_page.url)
            print(f"[listen][{event}] {target_page.url}")

        def on_response(response):
            request = response.request
            parsed = urlsplit(request.url)

            # API logs intentionally omit static assets. Diagnostics still
            # records document/script responses so a blank Angular tab can
            # be traced through HTML and bundle loading without storing the
            # large JavaScript response bodies.
            if request.resource_type in ("document", "script"):
                _write_diagnostic(
                    "resource_response",
                    method=request.method,
                    resource_type=request.resource_type,
                    url=request.url,
                    status_code=response.status,
                    content_type=response.header_value("content-type") or "",
                )
                print(f"[listen][{request.resource_type}] {request.url} -> {response.status}")

            # Grab the auth token regardless of the host filter below, so we
            # can log this session out for real on exit - leaving sessions
            # dangling (as earlier runs of this script did) can leave the
            # account's WebRTC/SIP registration stuck, blocking future runs
            # from going AVAILABLE at all.
            if request.method == "POST" and request.url.rstrip("/").endswith("/auth/doLogin"):
                auth["token"] = response.header_value("authkey")

            if target_host not in (parsed.hostname or "").lower():
                return
            if _is_noise(parsed):
                return

            try:
                res_body = response.text()
            except Exception:
                res_body = ""

            record = {
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "method": request.method,
                "scheme": parsed.scheme,
                "host": parsed.hostname,
                "port": parsed.port,
                "path": parsed.path,
                "query": dict(parse_qsl(parsed.query)),
                "request_headers": {
                    k: v for k, v in request.headers.items() if k.lower() not in DROP_REQUEST_HEADERS
                },
                "request_body": _truncate(request.post_data or ""),
                "status_code": response.status,
                "response_headers": dict(response.headers),
                "response_body": _truncate(res_body),
            }

            with OUTPUT_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")

            print(f"[listen] {request.method} {parsed.path} -> {response.status}")

        def on_websocket(ws):
            # SIP/WebRTC signaling runs over a *separate* websocket host
            # (webrtc-stg.teamsolutions.am, not kubestg1) that on_response's
            # host filter would otherwise exclude entirely, and Playwright's
            # "response" event only sees the initial 101 upgrade anyway, not
            # the actual SIP frames after that - so this is unfiltered by
            # host, log every websocket's traffic.
            print(f"[listen][ws] OPEN {ws.url}")

            def log_frame(direction, payload):
                text = payload if isinstance(payload, str) else f"<binary, {len(payload)} bytes>"
                record = {
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "ws_url": ws.url,
                    "direction": direction,
                    "payload": _truncate(text, limit=2000),
                }
                with WS_OUTPUT_FILE.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
                print(f"[listen][ws {direction}] {text[:300]}")

            ws.on("framesent", lambda payload: log_frame("sent", payload))
            ws.on("framereceived", lambda payload: log_frame("received", payload))
            ws.on("close", lambda: print(f"[listen][ws] CLOSE {ws.url}"))

        attach(page)
        pages = [page]  # most recently opened tab is pages[-1] - see "locators" command below

        def on_new_page(new_page):
            attach(new_page)
            pages.append(new_page)
            opener = new_page.opener()
            _write_diagnostic(
                "page_created",
                page_url=new_page.url,
                opener_url=opener.url if opener else "",
            )
            print(f"[listen] new tab opened - now capturing it too: {new_page.url}")
            try:
                # A real browser switches focus to a newly opened tab -
                # Playwright doesn't do this automatically, so without this
                # you'd stay looking at the old tab and could easily mistake
                # "I'm not looking at the new one yet" for "it's blank".
                new_page.bring_to_front()
            except Exception as exc:
                print(f"[listen] couldn't switch focus to the new tab: {exc}")

        context.on("page", on_new_page)

        page.goto(url)

        username = os.environ.get("LISTEN_USERNAME", "").strip()
        password = os.environ.get("LISTEN_PASSWORD", "").strip()
        if username and password:
            try:
                page.locator(f"xpath={USERNAME_XPATH}").fill(username)
                page.locator(f"xpath={PASSWORD_XPATH}").fill(password)
                page.locator(f"xpath={LOGIN_BUTTON_XPATH}").click()
                page.locator(f"xpath={NUMBER_INPUT_XPATH}").wait_for(state="visible", timeout=20000)
                print(f"[listen] auto-logged in as {username}")
            except Exception as exc:
                print(f"[listen] auto-login failed ({exc}) - log in manually in the window")
        else:
            print("[listen] no LISTEN_USERNAME/LISTEN_PASSWORD set - log in manually in the window")

        print("")
        print("Click through whatever flow you want captured (extension, call, hangup, ...).")
        print("Type 'locators' any time to open the Playwright Inspector on the most recently")
        print("opened tab (pick an element's locator, or hit Record) - Resume in its window to")
        print("come back here. Type 'end' to stop capturing, log out, and close the browser.")
        # input() blocks Python's main thread. With Playwright's synchronous
        # API that also prevents browser events from being dispatched while
        # the user clicks manually. Read terminal commands on a background
        # thread and keep pumping Playwright on the main thread instead.
        command_queue = queue.Queue()

        def read_commands():
            while True:
                try:
                    cmd = input("\n> ").strip().lower()
                except EOFError:
                    cmd = "end"
                command_queue.put(cmd)
                if cmd == "end":
                    return

        threading.Thread(target=read_commands, daemon=True).start()

        while True:
            try:
                cmd = command_queue.get_nowait()
            except queue.Empty:
                page.wait_for_timeout(250)
                continue

            if cmd == "end":
                break
            elif cmd == "locators":
                target = pages[-1]
                print(f"[listen] opening Inspector on: {target.url}")
                target.pause()
                print("[listen] Inspector closed/resumed - back at the prompt.")
            elif cmd:
                print("Type 'locators' or 'end'.")

        if auth["token"]:
            try:
                # doLogout itself succeeds with a real 302 - kubestg1's
                # Location header on that redirect is server-side broken
                # (wrong scheme/port), so don't follow it; a 302 here is
                # success (same behaviour as ../playwright/load_test.py).
                resp = context.request.get(
                    f"https://{target_host}/auth/doLogout",
                    params={"accessToken": auth["token"]},
                    max_redirects=0,
                )
                print(f"[listen] logged out (status {resp.status})")
            except Exception as exc:
                print(f"[listen] logout failed: {exc}")
        else:
            print("[listen] no captured token - nothing to log out (manual login, or login never happened)")

        browser.close()


if __name__ == "__main__":
    main()
