"""Single-window interactive dialer: opens one real browser window (so you
can click around and inspect it by hand, same as the listener), auto-logs in,
then waits on a terminal prompt.

Locators below came from real playwright codegen/Inspector recordings of
actual calls, not guessed - most recently updated 2026-09-15 for the
redesigned dashboard (data-testid attributes, PrimeNG buttons). See the
CONFIRMED/UNCONFIRMED breakdown in load_test.py's selectors section - same
selectors are shared in spirit here.
- The AVAILABLE status is NOT automatic - it's a button that has to be
  clicked, which now opens a menu including "AVAILABLE" as an option
  (pre-redesign it toggled directly).
- Hangup is the PrimeNG `.ui-button-danger` button (was `call_end` by role
  pre-redesign).
- A `BUSY` indicator appears as its own element if the destination is busy -
  UNCONFIRMED post-redesign, still using the pre-redesign guess.
- If a call was actually reached (not busy) and then hung up, the agent's
  status becomes "TICKET" and needs an explicit `get_by_role("button",
  name="Resolve")` click to go back to AVAILABLE. A busy/unreached call goes
  straight back to AVAILABLE with no resolution needed.

Setup: playwright and chromium are already installed in the project venv.

Usage:
    $env:LOAD_TEST_BASE_URL = "https://kubestg1.teamsolutions.am"
    $env:DIAL_USERNAME = "test_admin_3"
    $env:DIAL_PASSWORD = "Test12345"
    $env:DIAL_NUMBER = "091045680"
    ..\\..\\.venv\\Scripts\\python.exe interactive_dialer.py

Commands at the prompt: call, hangup, resolve, locators, end.
- "locators" opens the real Playwright Inspector attached to this same
  already-logged-in page (same fake-mic/WebRTC setup that makes calling
  actually work) - use its "Pick locator" tool to click any element and
  read its locator, or "Record" to generate action code, instead of a raw
  `playwright codegen` browser that lacks the working call setup.
"""

import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
RESULTS_DIR = HERE.parent / "results"

NOISE_EXTENSIONS = (
    ".js", ".css", ".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp",
    ".woff", ".woff2", ".ttf", ".ico", ".map",
)


def _truncate(text, limit=1000):
    if not text:
        return ""
    if len(text) > limit:
        return text[:limit] + f"...<truncated, {len(text)} total chars>"
    return text


def try_resolve(page):
    """Best-effort port of a real recorded resolve sequence - only needed if
    a call was actually reached (status becomes TICKET, not straight back
    to AVAILABLE). Uses .first since the recording's nth(5) was specific to
    that session's accumulated call history, not a stable index. Returns
    (resolved: bool, note: str) - self-contained, checks status itself, so
    it's safe to call speculatively after a hangup."""
    try:
        status_text = status_button(page).inner_text().strip().upper()
    except Exception as exc:
        return False, f"couldn't read status ({exc})"
    if status_text != "TICKET":
        return False, f"status is '{status_text}', not TICKET - nothing to resolve"
    try:
        page.locator("div").filter(has_text="Calltimer").first.click()
        page.locator("div").filter(has_text=re.compile(r"^TICKET$")).first.click()
        page.get_by_role("button", name="Resolve").click()
        return True, "resolved"
    except Exception as exc:
        return False, (f"resolve failed ({exc}) - the resolution panel's structure may differ from "
                        "what was recorded, check it manually")


def attach_traffic_capture(page, username, target_host, traffic_path, ws_path):
    """Same capture as load_test.py's attach_traffic_capture, ported to the
    sync API - so a manual run through this script produces a directly
    comparable SIP/API trace to the automated load_test.py runs, instead of
    us only having logs for the automated (stalling) side."""

    def on_response(response):
        request = response.request
        parsed = urlsplit(request.url)
        if target_host not in (parsed.hostname or "").lower():
            return
        if parsed.path.lower().endswith(NOISE_EXTENSIONS):
            return
        record = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "username": username,
            "method": request.method,
            "path": parsed.path,
            "status_code": response.status,
        }
        with traffic_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def on_websocket(ws):
        def log_frame(direction, payload):
            text = payload if isinstance(payload, str) else f"<binary, {len(payload)} bytes>"
            record = {
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "username": username,
                "ws_url": ws.url,
                "direction": direction,
                "payload": _truncate(text),
            }
            with ws_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")

        ws.on("framesent", lambda payload: log_frame("sent", payload))
        ws.on("framereceived", lambda payload: log_frame("received", payload))

    page.on("response", on_response)
    page.on("websocket", on_websocket)


# Updated for the new design (2026-09-15), from a real Playwright Inspector
# "Record" session against the live redesigned dashboard (see load_test.py
# for the full confirmed/unconfirmed breakdown - same selectors here).
USERNAME_CSS = '[data-testid="username-input"]'  # INFERRED - not confirmed, verify
PASSWORD_CSS = '[data-testid="password-input"]'  # confirmed
NUMBER_INPUT_CSS = '[data-testid="phoneNumber-input"]'  # confirmed

# Confirmed 2026-09-15 (2nd recording): the status control is a real
# `role=button` whose accessible name IS the current status word (e.g.
# "AVAILABLE", "COACHING") - the old ".header-dropdown-status button" CSS
# class is confirmed dead (30s timeout, 0 matches). Matches any known
# status word since the label varies - extend STATUS_LABELS if a new one
# shows up and this stops matching it.
STATUS_LABELS = ("AVAILABLE", "UNAVAILABLE", "COACHING", "DND", "ONLY_OUTGOING", "ON BREAK", "BREAK", "TICKET")
STATUS_LABEL_PATTERN = re.compile("|".join(re.escape(s) for s in STATUS_LABELS))


def login_button(page):
    return page.get_by_role("button", name="Login")  # confirmed


def call_button(page):
    return page.get_by_role("button", name="Call", exact=True)  # confirmed


def hangup_button(page):
    return page.locator(".p-element.p-ripple.ui-button-danger")  # confirmed


def status_button(page):
    # .first because once a status menu is open, "AVAILABLE" etc. may also
    # appear as a menu item matching this same pattern.
    return page.get_by_role("button", name=STATUS_LABEL_PATTERN).first


def main():
    base_url = os.environ.get("LOAD_TEST_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        raise SystemExit('Set $env:LOAD_TEST_BASE_URL first, e.g. $env:LOAD_TEST_BASE_URL = "https://kubestg1.teamsolutions.am"')
    username = os.environ.get("DIAL_USERNAME", "").strip()
    password = os.environ.get("DIAL_PASSWORD", "").strip()
    number = os.environ.get("DIAL_NUMBER", "").strip()

    target_host = (urlsplit(base_url).hostname or "").lower()
    RESULTS_DIR.mkdir(exist_ok=True)
    run_id = time.strftime("%Y%m%d_%H%M%S")
    traffic_path = RESULTS_DIR / f"manual_run_{run_id}_api_traffic.jsonl"
    ws_path = RESULTS_DIR / f"manual_run_{run_id}_ws_traffic.jsonl"
    print(f"Tracking API traffic -> {traffic_path}")
    print(f"Tracking SIP/websocket traffic -> {ws_path}")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=False,
            args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"],
        )
        context = browser.new_context(ignore_https_errors=True, permissions=["microphone"])
        page = context.new_page()
        attach_traffic_capture(page, username or "manual", target_host, traffic_path, ws_path)

        auth = {"token": None}

        def track_login(response):
            if response.request.method == "POST" and response.url.rstrip("/").endswith("/auth/doLogin"):
                auth["token"] = response.header_value("authkey")

        page.on("response", track_login)

        page.goto(base_url, wait_until="domcontentloaded")

        if username and password:
            try:
                page.locator(USERNAME_CSS).fill(username)
                page.locator(PASSWORD_CSS).fill(password)
                login_button(page).click()
                page.locator(NUMBER_INPUT_CSS).wait_for(state="visible", timeout=20000)
                print(f"logged in as {username}")

                status_btn = status_button(page)
                status_text = status_btn.inner_text().strip().upper()
                if status_text != "AVAILABLE":
                    # This is a button, not a passive badge - it needs an
                    # actual click to make the agent available. New design:
                    # clicking it opens a menu that includes "AVAILABLE" as
                    # a selectable option - click that too if it shows up.
                    status_btn.click()
                    try:
                        page.get_by_role("button", name="AVAILABLE", exact=True).click(timeout=3000)
                    except Exception:
                        pass
                for _ in range(40):
                    status_text = status_btn.inner_text().strip().upper()
                    if status_text == "AVAILABLE":
                        break
                    time.sleep(0.5)
                print(f"status: {status_text}")
            except Exception as exc:
                print(f"auto-login failed ({exc}) - log in manually in the window")
        else:
            print("no DIAL_USERNAME/DIAL_PASSWORD set - log in manually in the window")

        print("")
        print("Commands: call, hangup, resolve, locators, end.")
        while True:
            cmd = input("\n> ").strip().lower()
            if cmd == "end":
                break

            elif cmd == "locators":
                # Opens the real Playwright Inspector attached to THIS
                # already-logged-in, correctly-configured page (fake mic
                # granted, WebRTC works) - use its "Pick locator" tool to
                # click any element and get its locator, or "Record" to
                # generate action code, same as `playwright codegen` but
                # without losing the working call setup that raw codegen's
                # separate plain browser doesn't have.
                print("Opening Playwright Inspector - use 'Pick locator' or 'Record' in its window.")
                print("Click 'Resume' in the Inspector when done to get back to this prompt.")
                page.pause()
                print("Inspector closed/resumed - back at the prompt.")

            elif cmd == "call":
                if not number:
                    print("DIAL_NUMBER not set - nothing to dial. Set $env:DIAL_NUMBER and restart, or type a number now:")
                    number_now = input("number: ").strip()
                    if not number_now:
                        print("no number given, skipping")
                        continue
                    dial_number = number_now
                else:
                    dial_number = number
                try:
                    number_input = page.locator(NUMBER_INPUT_CSS)
                    number_input.fill(dial_number)
                    call_button(page).click()
                    print(f"dialed {dial_number}")
                    # UNCONFIRMED after the redesign - see load_test.py's
                    # place_call_one() note. Only "Calling..." was observed
                    # in the post-redesign recording so far.
                    busy = page.locator("div").filter(has_text=re.compile(r"^BUSY$"))
                    try:
                        busy.first.wait_for(state="visible", timeout=8000)
                        print("BUSY - destination did not answer")
                    except Exception:
                        print("no BUSY seen within 8s - likely ringing/connected")
                except Exception as exc:
                    print(f"dial failed: {exc}")

            elif cmd == "hangup":
                try:
                    hangup_button(page).click()
                    print("hung up")
                except Exception as exc:
                    print(f"hangup failed: {exc}")
                    continue
                # If the call was actually reached, status is now TICKET,
                # not AVAILABLE - give the UI a moment to switch, then
                # resolve automatically so a hangup never leaves you stuck
                # needing a separate manual "resolve".
                time.sleep(1)
                resolved, note = try_resolve(page)
                if resolved:
                    print("call was reached - auto-resolved back to AVAILABLE")
                else:
                    print(f"no resolution needed ({note})")

            elif cmd == "resolve":
                resolved, note = try_resolve(page)
                print(note if not resolved else "resolved")

            else:
                print("Type 'call', 'hangup', 'resolve', 'locators', or 'end'.")

        if auth["token"]:
            try:
                resp = context.request.get(
                    f"{base_url}/auth/doLogout", params={"accessToken": auth["token"]}, max_redirects=0
                )
                print(f"logged out (status {resp.status})")
            except Exception as exc:
                print(f"logout failed: {exc}")

        browser.close()


if __name__ == "__main__":
    main()
