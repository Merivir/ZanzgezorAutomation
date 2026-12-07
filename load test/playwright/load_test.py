"""Playwright-based load test: N concurrent, isolated browser sessions each
log in and (optionally) place a call - driving the real UI so any real
WebRTC/SIP media negotiation the softphone widget does happens for real. This
replaces the JMeter approach for the call stage, since JMeter's plain HTTP
samplers can't drive in-browser WebRTC.

There is no "select an extension" step on kubestg1 - confirmed by inspecting
the live dashboard: test accounts are already AVAILABLE immediately after
login with their extension pre-assigned (shown next to the status button,
e.g. "1020 (webrtc)"). The status dropdown only lists *other* statuses to
switch into (DND, ONLY_OUTGOING, COACHING, ...) - AVAILABLE isn't offered
there because it's already the current one. So the real flow is just
login -> dial -> Call.

Each "agent" gets its own Chromium browser process (not just its own
BrowserContext inside a shared process) - one user, one browser, one token,
launched to close, so there's nothing shared between agents to doubt.

Selectors are ported from the existing Selenium page objects
(tests/pages/login_page.py, tests/pages/softphone_page.py) so this drives the
same real elements the functional test suite already validates - that repo
itself is untouched, this only reads its selector logic for reference.

Hangup is the real `call_end` button (found via a playwright codegen
recording of an actual call, not guessed) - `hangup_all()` clicks it for
every agent; agents with no active call just don't have that button visible,
so it's a no-op for them, not an error.

All agents log in first; nothing dials automatically. Once logged in, the
run waits on an interactive prompt:
  - "call"   - place a call for every agent at once (from data/6Client.csv,
               cycled across agents) - a real concurrent burst, triggered
               exactly when you want it. Repeatable; only agents currently
               AVAILABLE actually redial - anyone still mid-call/TICKET is
               skipped with the reason shown.
  - "hangup" - hang up every agent's active call at once. No-op for agents
               that aren't in a call.
  - "end"    - log everyone out for real and close.

The AVAILABLE status is read, not clicked, by default - that alone is enough
for most sessions (confirmed: read-only polling got 8/10 agents to AVAILABLE
in a real run). login_agent() clicks the status button only as a fallback if
polling alone doesn't get there, for accounts that come up in some other
state.

Setup: playwright and chromium are already installed in the project venv
(see ../capture/README.md).

Usage:
    $env:LOAD_TEST_BASE_URL = "https://kubestg1.teamsolutions.am"
    ..\\..\\.venv\\Scripts\\python.exe load_test.py --users 10
    # dry run (login only, no dialing):
    ..\\..\\.venv\\Scripts\\python.exe load_test.py --users 10 --no-place-call
    # login, then type 'call' at the prompt to dial for real (numbers confirmed safe):
    ..\\..\\.venv\\Scripts\\python.exe load_test.py --users 10 --place-call
"""

import argparse
import asyncio
import csv
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE.parent / "data"
RESULTS_DIR = HERE.parent / "results"

USERS_CSV = DATA_DIR / "101users.csv"
NUMBERS_CSV = DATA_DIR / "6Client.csv"

# --- selectors ---
#
# Updated for the new design (2026-09-15), from a real Playwright Inspector
# "Record" session against the live redesigned dashboard - the app switched
# to data-testid attributes for form fields and PrimeNG-styled buttons, so
# the old fuzzy placeholder/name/id XPaths from the previous design no
# longer apply for these. CONFIRMED from that recording: password input,
# Login button, number input, Call button, the hangup (call_end) button.
# STILL UNCONFIRMED (best-effort/inferred, not from a recording - verify
# and fix if login/status breaks): username input (guessed to follow the
# same "<field>-input" testid convention as password/phoneNumber). The BUSY
# indicator also wasn't observed in the recording (only "Calling..." was) -
# still using the pre-redesign guess there too.
#
# Status control (confirmed 2026-09-15, 2nd recording): it's a real
# `role=button` whose accessible name IS the current status word (e.g.
# "AVAILABLE", "COACHING") - not a fixed CSS class like the old
# ".header-dropdown-status button" (confirmed dead: 30s timeout, 0 matches).
# Since the label varies, status_button() below matches any known status
# word via regex rather than one fixed name.

UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
LOWER = "abcdefghijklmnopqrstuvwxyz"

USERNAME_CSS = '[data-testid="username-input"]'  # INFERRED - not confirmed, verify
PASSWORD_CSS = '[data-testid="password-input"]'  # confirmed
NUMBER_INPUT_CSS = '[data-testid="phoneNumber-input"]'  # confirmed

# Every status word this dashboard is known to show in the top bar (from the
# pre-redesign docstring's "DND, ONLY_OUTGOING, COACHING" list plus the
# confirmed AVAILABLE/UNAVAILABLE/TICKET ones) - extend this if a new status
# name shows up and the regex below stops matching it.
STATUS_LABELS = ("AVAILABLE", "UNAVAILABLE", "COACHING", "DND", "ONLY_OUTGOING", "ON BREAK", "BREAK", "TICKET")
STATUS_LABEL_PATTERN = re.compile("|".join(re.escape(s) for s in STATUS_LABELS))


def login_button(page):
    return page.get_by_role("button", name="Login")  # confirmed


def call_button(page):
    return page.get_by_role("button", name="Call", exact=True)  # confirmed


def hangup_button(page):
    return page.locator(".p-element.p-ripple.ui-button-danger")  # confirmed (PrimeNG danger-styled button)


def status_button(page):
    # .first because once a status menu is open, "AVAILABLE" etc. may also
    # appear as a menu item matching this same pattern - the toggle button
    # itself is the one present before any menu is opened, so it matches
    # first in document order.
    return page.get_by_role("button", name=STATUS_LABEL_PATTERN).first


NOISE_EXTENSIONS = (
    ".js", ".css", ".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp",
    ".woff", ".woff2", ".ttf", ".ico", ".map",
)


def _truncate(text, limit=4000):
    if not text:
        return ""
    if len(text) > limit:
        return text[:limit] + f"...<truncated, {len(text)} total chars>"
    return text


# --- data loading ---


def load_users(count: int):
    rows = []
    with USERS_CSV.open(encoding="utf-8") as f:
        for row in csv.reader(f):
            if not row or not row[0].strip():
                continue
            rows.append((row[0].strip(), row[1].strip()))
    if len(rows) < count:
        raise SystemExit(f"Only {len(rows)} users in {USERS_CSV}, need {count}")
    return rows[:count]


def load_column(path: Path, skip_header: bool):
    values = []
    with path.open(encoding="utf-8") as f:
        for i, row in enumerate(csv.reader(f)):
            if skip_header and i == 0:
                continue
            if row and row[0].strip():
                values.append(row[0].strip())
    return values


# --- per-agent flow ---


def attach_traffic_capture(page, username, target_host, traffic_path, ws_path):
    """Logs every HTTP request/response and every SIP websocket frame for
    this agent's whole session (login through hangup), tagged with username,
    to shared per-run files - so when an agent fails or doesn't go
    AVAILABLE, you can filter the log by username and see exactly which API
    call or SIP REGISTER/response it actually got, instead of guessing from
    a login_ok/available boolean alone."""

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
        # SIP/WebRTC signaling runs on a separate host (webrtc-stg...) that
        # the HTTP host filter above would exclude - log every websocket
        # unfiltered, same as the capture listener.
        def log_frame(direction, payload):
            text = payload if isinstance(payload, str) else f"<binary, {len(payload)} bytes>"
            record = {
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "username": username,
                "ws_url": ws.url,
                "direction": direction,
                "payload": _truncate(text, limit=1000),
            }
            with ws_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")

        ws.on("framesent", lambda payload: log_frame("sent", payload))
        ws.on("framereceived", lambda payload: log_frame("received", payload))

    page.on("response", on_response)
    page.on("websocket", on_websocket)


async def login_agent(page, index, username, password, base_url, result):
    async def track_login_response(response):
        # doLogin's auth token comes back in the "authkey" response header
        # (confirmed via the JMeter capture) - grab it so we can log this
        # agent out for real later instead of just dropping the session.
        if response.request.method == "POST" and response.url.rstrip("/").endswith("/auth/doLogin"):
            result["token"] = await response.header_value("authkey")

    page.on("response", track_login_response)

    try:
        t0 = time.monotonic()

        for candidate in (base_url, f"{base_url}/login", f"{base_url}/login/"):
            await page.goto(candidate, wait_until="domcontentloaded")
            try:
                await page.locator(USERNAME_CSS).wait_for(state="visible", timeout=5000)
                await page.locator(PASSWORD_CSS).wait_for(state="visible", timeout=5000)
                break
            except Exception:
                continue
        else:
            raise RuntimeError("login form not found at any candidate URL")

        await page.locator(USERNAME_CSS).fill(username)
        await page.locator(PASSWORD_CSS).fill(password)
        await login_button(page).click()

        # A concrete element only present once the dashboard/dialer loaded.
        await page.locator(NUMBER_INPUT_CSS).wait_for(state="visible", timeout=20000)
        result["login_ok"] = True
        result["login_ms"] = round((time.monotonic() - t0) * 1000)

        try:
            # This badge appears to reflect real-time WebRTC/SIP registration
            # status - it can read UNAVAILABLE for a few seconds after login
            # while that registration is still in progress (more likely
            # under concurrent load). Just polling (no click) is normally
            # enough. Exact match matters: "AVAILABLE" is a literal substring
            # of "UNAVAILABLE".
            status_btn = status_button(page)
            status_text = ""
            clicked = False
            for attempt in range(40):
                status_text = (await status_btn.inner_text()).strip().upper()
                if status_text == "AVAILABLE":
                    break
                # Fallback only - polling alone is normally sufficient.
                # If still not there halfway through the wait, try clicking
                # once (it's a real button, not just a badge) in case this
                # account came up in some other state. New design: clicking
                # the status control opens a menu that includes "AVAILABLE"
                # as a selectable option (previously it toggled directly) -
                # click that option too if it shows up.
                if attempt == 20 and not clicked:
                    clicked = True
                    try:
                        await status_btn.click()
                        await page.get_by_role("button", name="AVAILABLE", exact=True).click(timeout=3000)
                    except Exception:
                        pass
                await asyncio.sleep(0.5)
            result["status_label"] = status_text
            result["available"] = status_text == "AVAILABLE"
            result["status_click_used"] = clicked
        except Exception as exc:
            result["error"] = f"status check failed: {exc}"

    except Exception as exc:
        result["error"] = result["error"] or str(exc)

    # page/context intentionally left open - main_async() keeps every agent's
    # session alive until you trigger "call" and/or type "end".
    return result


async def place_call_one(page, result, number):
    """Returns True if this call actually fired a fresh fill+click just now,
    False if it was skipped (no number, not AVAILABLE) or failed - callers
    must check this instead of result["call_placed"] alone, which stays
    True on a skipped repeat and would otherwise look identical to a fresh
    success in the log.

    Whether to (re)dial is decided purely from the agent's live AVAILABLE
    status, not from result["call_placed"] - that flag only tells you a
    call was placed *at some point*, it never gets cleared just because a
    BUSY call auto-resolved back to AVAILABLE in the UI without us ever
    seeing/clicking a call_end button (hangup_one has nothing to click in
    that case, so it can't reset the flag either). Trusting the stale flag
    here caused agents whose BUSY call had already self-resolved to be
    silently skipped on a repeat "call" command, even though they were
    genuinely free to dial again - a real bug, not intended behavior."""
    if not number:
        result["call_error"] = "no number assigned"
        return False

    # Live status, right now - not the snapshot from login, and not the
    # call_placed flag from an earlier dial. An agent's login-time
    # "available" can be stale (it may have recovered since, or dropped
    # since) by the time you actually type "call".
    try:
        status_text = (await status_button(page).inner_text()).strip().upper()
    except Exception:
        status_text = "UNKNOWN"
    if status_text != "AVAILABLE":
        result["call_error"] = f"not AVAILABLE right now (status: {status_text}) - skipped, can't call"
        return False

    try:
        number_input = page.locator(NUMBER_INPUT_CSS)
        await number_input.fill(str(number))
        await call_button(page).click()
        result["call_placed"] = True
        result["call_number"] = number

        # A BUSY indicator appearing is real confirmation the call actually
        # reached the PBX and got processed - not just that our click didn't
        # throw an exception. These are "without balance" sink numbers, so
        # BUSY (rather than an answer) is the expected, valid outcome.
        #
        # UNCONFIRMED after the redesign: the "BUSY" text div wasn't
        # observed in the post-redesign recording (only "Calling..." was,
        # before the call was hung up) - this selector is still the
        # pre-redesign guess. If it never confirms after the redesign,
        # re-run interactive_dialer.py's "locators" command and let a real
        # call ring through to a genuinely busy number to see what the new
        # indicator actually looks like.
        try:
            busy = page.locator("div").filter(has_text=re.compile(r"^BUSY$"))
            await busy.first.wait_for(state="visible", timeout=8000)
            result["busy_confirmed"] = True
        except Exception:
            result["busy_confirmed"] = False

        return True
    except Exception as exc:
        result["call_error"] = str(exc)
        return False


async def resolve_one(page, result):
    """Best-effort port of the real recorded resolve sequence (see
    interactive_dialer.py) - only needed if a call was actually reached (not
    busy) and then hung up, which leaves the agent's status as "TICKET"
    instead of dropping straight back to AVAILABLE. Self-contained: checks
    status itself, so it's safe to call speculatively - a no-op if there's
    nothing to resolve."""
    try:
        status_text = (await status_button(page).inner_text()).strip().upper()
    except Exception:
        status_text = "UNKNOWN"
    if status_text != "TICKET":
        result["resolved"] = False
        return False
    try:
        await page.locator("div").filter(has_text="Calltimer").first.click()
        await page.locator("div").filter(has_text=re.compile(r"^TICKET$")).first.click()
        await page.get_by_role("button", name="Resolve").click()
        result["resolved"] = True
        return True
    except Exception as exc:
        result["resolve_error"] = str(exc)
        return False


async def hangup_one(page, result):
    try:
        # A short timeout, not the default 30s: agents with no active call
        # simply don't have this button visible, and that's expected, not
        # an error - we don't want to hang the whole "hangup" command
        # waiting out a long timeout for every idle agent.
        button = hangup_button(page)
        await button.wait_for(state="visible", timeout=2000)
        await button.click()
        result["hangup_ok"] = True
        result["call_placed"] = False
    except Exception:
        result["hangup_ok"] = False  # no active call - nothing to do
        return

    # If the call was actually reached (not busy), hanging up drops the
    # agent into "TICKET" status, not straight back to AVAILABLE, and it
    # needs an explicit Resolve click before the agent can take another
    # call. Give the UI a moment to switch to TICKET, then resolve it
    # automatically so a hangup always leaves the agent AVAILABLE again
    # without a separate manual step.
    await asyncio.sleep(1)
    await resolve_one(page, result)


async def main_async(args):
    users = load_users(args.users)
    numbers = load_column(NUMBERS_CSV, skip_header=False) if args.place_call else []

    base_url = os.environ.get("LOAD_TEST_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        raise SystemExit('Set $env:LOAD_TEST_BASE_URL first, e.g. $env:LOAD_TEST_BASE_URL = "https://kubestg1.teamsolutions.am"')

    target_host = (urlsplit(base_url).hostname or "").lower()

    RESULTS_DIR.mkdir(exist_ok=True)
    run_id = time.strftime("%Y%m%d_%H%M%S")
    traffic_path = RESULTS_DIR / f"playwright_run_{run_id}_api_traffic.jsonl"
    ws_path = RESULTS_DIR / f"playwright_run_{run_id}_ws_traffic.jsonl"
    print(f"Tracking API traffic -> {traffic_path}")
    print(f"Tracking SIP/websocket traffic -> {ws_path}")

    stagger = args.stagger_seconds if args.stagger_seconds is not None else (
        args.ramp_seconds / args.users if args.users and args.ramp_seconds else 0
    )

    async with async_playwright() as p:
        # WebRTC needs mic access; without these the site's getUserMedia()
        # call would sit behind a real "Allow microphone" browser prompt that
        # nothing here can click. --use-fake-device-for-media-stream feeds
        # a synthetic audio source instead of requiring real hardware -
        # fine for load testing.
        #
        # One full Chromium *process* per agent (not just one shared process
        # with N contexts) - each user's cookies/localStorage/token live in
        # their own process from launch to close, with nothing in between
        # them to doubt. Heavier than sharing one process, but for this
        # user-count it's a fine trade for zero ambiguity about token/session
        # isolation.
        async def start(i, username, password):
            if stagger:
                await asyncio.sleep(stagger * i)
            browser = await p.chromium.launch(
                headless=args.headless,
                args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"],
            )
            context = await browser.new_context(ignore_https_errors=True, permissions=["microphone"])
            page = await context.new_page()
            attach_traffic_capture(page, username, target_host, traffic_path, ws_path)
            result = {
                "index": i, "username": username, "login_ok": False, "login_ms": None,
                "status_label": None, "available": False, "status_click_used": False,
                "call_placed": False, "busy_confirmed": None, "token": None, "error": None,
            }
            print(f"[{i+1}/{args.users}] starting {username}")
            await login_agent(page, i, username, password, base_url, result)
            status = "OK" if result["login_ok"] and not result["error"] else "FAIL"
            print(f"[{i+1}/{args.users}] {username}: {status} login={result['login_ms']}ms error={result['error']}")
            return result, browser, context, page

        tasks = [start(i, u, pw) for i, (u, pw) in enumerate(users)]
        agents = await asyncio.gather(*tasks)  # list of (result, browser, context, page)
        results = [r for r, _, _, _ in agents]

        ok = sum(1 for r in results if r["login_ok"] and not r["error"])
        print(f"\n{ok}/{len(results)} agents fully OK. Sessions are staying open.")

        def parse_agent_selector(arg_text):
            """'' -> everyone. '5' -> first 5 agents. '3-7' -> agents 3
            through 7 (1-based, inclusive). '1,4,9' -> exactly those agents
            (1-based). Returns a list of 0-based indices, or None if the
            text couldn't be parsed (caller should report that clearly
            instead of silently defaulting to "everyone")."""
            arg_text = arg_text.strip()
            if not arg_text:
                return list(range(len(agents)))
            try:
                if "-" in arg_text:
                    start, end = arg_text.split("-", 1)
                    return list(range(int(start) - 1, int(end)))
                if "," in arg_text:
                    return [int(x) - 1 for x in arg_text.split(",") if x.strip()]
                return list(range(int(arg_text)))  # "5" -> first 5 agents
            except ValueError:
                return None

        if args.place_call:
            print(
                "\nType 'call' to place a call for every agent at once (from data/6Client.csv, "
                "cycled across agents), or 'call 5' / 'call 3-7' / 'call 1,4,9' to target only "
                "some agents (first 5 / agents 3-7 / exactly those, 1-based). Same targeting "
                "works for 'hangup'/'resolve'. 'end' logs everyone out and closes."
            )
        else:
            print("\n(started without --place-call, so 'call'/'hangup' aren't available this run)")

        loop = asyncio.get_event_loop()
        while True:
            typed_raw = (await loop.run_in_executor(None, input, "\n> ")).strip()
            typed = typed_raw.lower()
            if typed == "end":
                break

            parts = typed.split(None, 1)
            command = parts[0] if parts else ""
            selector_text = parts[1] if len(parts) > 1 else ""

            if command == "call" and args.place_call:
                targets = parse_agent_selector(selector_text)
                if targets is None:
                    print(f"Couldn't parse {selector_text!r} - use 'call', 'call 5', 'call 3-7', or 'call 1,4,9'.")
                    continue
                print(f"Placing calls for {len(targets)} agent(s)...")

                async def call_one(i, result, page):
                    number = numbers[i % len(numbers)] if numbers else None
                    dialed_now = await place_call_one(page, result, number)
                    if dialed_now:
                        busy_note = "BUSY confirmed" if result.get("busy_confirmed") else "no BUSY seen in 8s - check manually"
                        outcome = f"OK (dialed just now, {busy_note})"
                    else:
                        outcome = f"skipped/FAIL ({result.get('call_error')})"
                    print(f"[{i+1}/{len(agents)}] {result['username']}: call -> {number} {outcome}")

                await asyncio.gather(*(call_one(i, agents[i][0], agents[i][3]) for i in targets if 0 <= i < len(agents)))
                print("Done placing calls. Type 'call' again, 'hangup', or 'end' to log out and close.")
            elif command == "hangup" and args.place_call:
                targets = parse_agent_selector(selector_text)
                if targets is None:
                    print(f"Couldn't parse {selector_text!r} - use 'hangup', 'hangup 5', 'hangup 3-7', or 'hangup 1,4,9'.")
                    continue
                print(f"Hanging up {len(targets)} agent(s)...")

                async def hangup_and_report(i, result, page):
                    await hangup_one(page, result)
                    if not result.get("hangup_ok"):
                        outcome = "nothing to hang up"
                    elif result.get("resolved"):
                        outcome = "hung up, was reached so auto-resolved back to AVAILABLE"
                    else:
                        outcome = "hung up (no resolution needed - was BUSY/unreached)"
                    print(f"[{i+1}/{len(agents)}] {result['username']}: {outcome}")

                await asyncio.gather(*(hangup_and_report(i, agents[i][0], agents[i][3]) for i in targets if 0 <= i < len(agents)))
                print("Done. Type 'call' to redial, or 'end' to log out and close.")
            elif command == "resolve" and args.place_call:
                targets = parse_agent_selector(selector_text)
                if targets is None:
                    print(f"Couldn't parse {selector_text!r} - use 'resolve', 'resolve 5', 'resolve 3-7', or 'resolve 1,4,9'.")
                    continue
                print(f"Resolving {len(targets)} agent(s) stuck in TICKET...")

                async def resolve_and_report(i, result, page):
                    resolved = await resolve_one(page, result)
                    outcome = "resolved back to AVAILABLE" if resolved else "not in TICKET - nothing to resolve"
                    print(f"[{i+1}/{len(agents)}] {result['username']}: {outcome}")

                await asyncio.gather(*(resolve_and_report(i, agents[i][0], agents[i][3]) for i in targets if 0 <= i < len(agents)))
                print("Done. Type 'call', 'hangup', or 'end' to log out and close.")
            elif command in ("call", "hangup", "resolve"):
                print("Started without --place-call - nothing to trigger. Type 'end' to log out and close.")
            else:
                print("Type 'call', 'hangup', 'resolve', or 'end' to log out and close." if args.place_call
                      else "Type 'end' to log out and close.")

        print("Logging out all agents...")

        async def logout_one(result, browser, context):
            if result.get("token"):
                try:
                    # doLogout itself succeeds with a real 302 - but on
                    # kubestg1 its Location header is server-side broken
                    # (malformed absolute URL, wrong scheme+port), and
                    # following it 400s. Same bug is visible in the JMeter
                    # pipeline's Logout thread group. Don't chase it - a 302
                    # here is the actual success signal.
                    resp = await context.request.get(
                        f"{base_url}/auth/doLogout",
                        params={"accessToken": result["token"]},
                        max_redirects=0,
                    )
                    result["logout_status"] = resp.status
                    result["logout_ok"] = resp.status == 302
                except Exception as exc:
                    result["logout_status"] = f"error: {exc}"
                    result["logout_ok"] = False
            else:
                result["logout_status"] = "skipped: no token (login never succeeded)"
                result["logout_ok"] = False
            await context.close()
            await browser.close()

        await asyncio.gather(*(logout_one(r, b, c) for r, b, c, _ in agents))

    RESULTS_DIR.mkdir(exist_ok=True)
    out_path = RESULTS_DIR / f"playwright_run_{time.strftime('%Y%m%d_%H%M%S')}.json"
    for r in results:
        r["had_token"] = bool(r.pop("token", None))  # don't persist raw auth tokens to disk
    out_path.write_text(json.dumps(results, indent=2), encoding="utf-8")

    print(f"\nDone. Report: {out_path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--users", type=int, default=10, help="Number of concurrent agents (default: 10)")
    parser.add_argument("--ramp-seconds", type=float, default=15, help="Spread agent starts over this many seconds total (default: 15) - ignored if --stagger-seconds is set")
    parser.add_argument("--stagger-seconds", type=float, default=None, help="Fixed delay between each agent's start, e.g. 1 for one per second - overrides --ramp-seconds")
    parser.add_argument("--headless", action="store_true", help="Run headless instead of headed (default: headed, so you can watch)")
    parser.add_argument(
        "--place-call", dest="place_call", action="store_true", default=False,
        help="Actually dial a number from data/6Client.csv after login (default: off - "
        "those numbers are unverified old-environment values, confirm they're safe before enabling this)",
    )
    parser.add_argument("--no-place-call", dest="place_call", action="store_false")
    args = parser.parse_args()

    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
