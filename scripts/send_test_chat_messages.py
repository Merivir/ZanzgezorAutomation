"""Sends test messages into teamy.teamsolutions.am's customer-facing webchat
widget, as if a real site visitor typed them - for load/volume-testing how
the operator/admin side (the dashboard at https://teamy.teamsolutions.am)
receives and handles chat messages. Ported from a real captured session
(2026-11-13, see ../load test/capture/captured_traffic.jsonl and
ws_traffic.jsonl, captured via ../load test/capture/listen_with_playwright.py
against the real widget at https://teamy.teamsolutions.am/frame/).

Confirmed flow - this is NOT a browser/UI thing on the visitor side (unlike
../load test/playwright/load_test.py's call placement, which always goes
through a real UI click because call placement IS the feature under test
here): sending a message is one WebSocket frame over a SockJS/STOMP
connection, same category as ../scripts/send_test_emails.py bypassing
Gmail's own UI - the point is testing the operator side, not re-testing the
widget's own UI.

  1. POST /webback/user (empty body) -> plain-text response is a fresh
     visitor userId (a UUID). One call per *new* simulated visitor/chat -
     reusing a userId continues an existing conversation instead of
     starting a new one.
  2. Open a SockJS-style WebSocket:
     wss://<host>/webback/webchat/<serverId 0-999>/<sessionId random>/websocket
     First frame received is the literal string "o" (SockJS "open").
  3. Send a STOMP CONNECT frame (wrapped SockJS-style as a JSON array
     containing one string): "CONNECT\naccept-version:1.0,1.1,1.2\n
     heart-beat:10000,10000\n\n\x00". Server replies with a SockJS "a[...]"
     frame wrapping a STOMP CONNECTED frame.
  4. Send a STOMP SEND frame per chat message:
       destination: /cc/message/<userId>/false/<urlencoded page URL of the
                    widget iframe, e.g. https://<host>/frame/?companyId=
                    <companyId>&version=1.7.6&nocache=<ms>>
       body (JSON): {"text": "...", "id": "<uuid>", "userId": "<userId>",
                     "companyId": "<companyId>", "date": <epoch ms>,
                     "draftMessage": false}
     Confirmed from the real capture: the visitor's name/email/phone
     (userFirstName/userLastName/userEmail/userPhoneNumber) only appear on
     the FIRST message of a new userId - that's how the widget attaches
     visitor identity info, not a separate "submit profile" call. Every
     later message in the same conversation omits those fields.

Company ID: the widget is scoped to a specific company/project
(companyId=6a579591d56b09a0f768bdee was captured for the "Between CC" test
project) - pass --company-id explicitly; there's no safe default since
sending into the wrong company's live chat queue would alert a real team.

Usage:
    # one visitor, one message:
    ..\\.venv\\Scripts\\python.exe send_test_chat_messages.py --company-id 6a579591d56b09a0f768bdee --text "Test message"

    # 20 separate simulated visitors, each starting a new chat:
    ..\\.venv\\Scripts\\python.exe send_test_chat_messages.py --company-id 6a579591d56b09a0f768bdee --visitors 20

    # one visitor having a 3-message conversation:
    ..\\.venv\\Scripts\\python.exe send_test_chat_messages.py --company-id 6a579591d56b09a0f768bdee --messages-per-visitor 3

    python send_test_chat_messages.py --dry-run
"""

import argparse
import json
import os
import random
import string
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import requests
import websocket

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.helpers.log_colors import cyan_text, green_text, red_text, yellow_text

DEFAULT_BASE_URL = "https://teamy.teamsolutions.am"
WIDGET_VERSION = "1.7.6"

# Meri's real number plus some nearby variations, so simulated visitors get a
# random-but-plausible phone instead of all sharing one fixed default.
PHONE_POOL = [
    "099462008",
    "099462001",
    "099462002",
    "099462003",
    "099462004",
    "099462005",
    "099462006",
    "099462007",
    "099462009",
    "099462010",
    "099462011",
]


def log(msg):
    print(f"[send_test_chat_messages] {msg}")


def create_visitor(base_url):
    resp = requests.post(f"{base_url}/webback/user", timeout=20)
    resp.raise_for_status()
    user_id = resp.text.strip()
    if not user_id:
        raise SystemExit("POST /webback/user returned an empty body - no visitor userId")
    return user_id


def _random_sockjs_id():
    server_id = f"{random.randint(0, 999):03d}"
    session_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
    return server_id, session_id


def _stomp_frame(command, headers, body=""):
    header_lines = "".join(f"{k}:{v}\n" for k, v in headers.items())
    return f"{command}\n{header_lines}\n{body}\x00"


def open_stomp_connection(base_url, timeout=10):
    ws_host = base_url.replace("https://", "wss://").replace("http://", "ws://")
    server_id, session_id = _random_sockjs_id()
    ws_url = f"{ws_host}/webback/webchat/{server_id}/{session_id}/websocket"
    ws = websocket.create_connection(
        ws_url, timeout=timeout,
        header=[
            # Both headers are required - without either one, the server's
            # Spring SockJS/STOMP handler throws a NullPointerException
            # during the upgrade and the handshake fails with a 500
            # (confirmed by bisecting against a raw socket handshake that
            # DID succeed: removing Sec-WebSocket-Protocol broke it, and
            # separately removing User-Agent broke it too - real browsers
            # always send both, so the server apparently never learned to
            # handle their absence gracefully). Neither is visible in
            # Playwright's page.on("websocket") capture, which only sees
            # frames after the handshake already succeeded - these were
            # found by replaying the handshake over a raw TLS socket.
            # websocket-client's own `subprotocols=` kwarg does NOT
            # reliably send the protocol header - confirmed it still
            # 500'd with that approach - so it's set manually here.
            "Sec-WebSocket-Protocol: v10.stomp, v11.stomp, v12.stomp",
            "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        ],
    )

    opened = ws.recv()
    if opened != "o":
        ws.close()
        raise SystemExit(f"expected SockJS open frame 'o', got: {opened!r}")

    connect_frame = _stomp_frame("CONNECT", {"accept-version": "1.0,1.1,1.2", "heart-beat": "10000,10000"})
    ws.send(json.dumps([connect_frame]))

    reply = ws.recv()
    if "CONNECTED" not in reply:
        ws.close()
        raise SystemExit(f"STOMP CONNECT wasn't acknowledged - got: {reply!r}")

    return ws


def send_chat_message(ws, base_url, company_id, user_id, text, first_message, profile, recv_timeout=3.0):
    frame_url = f"{base_url}/frame/?companyId={company_id}&version={WIDGET_VERSION}&nocache={int(time.time() * 1000)}"
    destination = f"/cc/message/{user_id}/false/{quote(frame_url, safe='')}"

    body = {
        "text": text,
        "id": str(uuid.uuid4()),
        "userId": user_id,
        "companyId": company_id,
        "date": int(time.time() * 1000),
        "draftMessage": False,
    }
    if first_message and profile:
        body["userFirstName"] = profile.get("first_name", "")
        body["userLastName"] = profile.get("last_name", "")
        body["userEmail"] = profile.get("email", "")
        body["userPhoneNumber"] = profile.get("phone", "")
        body["quickReplyPayload"] = 0
    body_json = json.dumps(body)

    frame = _stomp_frame("SEND", {"destination": destination, "content-length": len(body_json.encode("utf-8"))}, body_json)
    ws.send(json.dumps([frame]))

    # Best-effort: a bot/operator auto-reply sometimes arrives quickly over
    # the same socket - grab it if there is one, but don't fail the send if
    # nothing comes back within the short window (a human operator reply
    # could take much longer than we want to wait here).
    ws.settimeout(recv_timeout)
    try:
        reply = ws.recv()
        return reply
    except websocket.WebSocketTimeoutException:
        return None


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help=f"Widget host (default: {DEFAULT_BASE_URL})")
    parser.add_argument("--company-id", default=None, help="Target company/project id - required unless --dry-run")
    parser.add_argument("--text", default="Test message", help="Message text to send (default: 'Test message')")
    parser.add_argument("--visitors", type=int, default=1, help="Number of separate simulated visitors/new chats (default: 1)")
    parser.add_argument("--messages-per-visitor", type=int, default=1, help="Messages sent per visitor, in the same conversation (default: 1)")
    parser.add_argument("--delay", type=float, default=1.0, help="Seconds between messages/visitors (default: 1)")
    parser.add_argument("--first-name", default="Test", help="Visitor first name, sent with the first message (default: Test)")
    parser.add_argument("--last-name", default="Customer", help="Visitor last name, sent with the first message (default: Customer)")
    parser.add_argument("--email", default=None, help="Visitor email, sent with the first message (default: test+<run_id>@mailinator.com)")
    parser.add_argument("--phone", default=None, help="Visitor phone number, sent with the first message (default: random pick from PHONE_POOL per visitor)")
    parser.add_argument("--dry-run", action="store_true", help="Print what would be sent without connecting to anything")
    return parser.parse_args()


def main():
    args = parse_args()
    if not args.company_id and not args.dry_run:
        raise SystemExit("--company-id is required (there's no safe default - see module docstring)")

    base_url = args.base_url.rstrip("/")
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")

    print(cyan_text(
        f"Run {run_id}: {args.visitors} visitor(s) x {args.messages_per_visitor} message(s) "
        f"to company {args.company_id!r} on {base_url}"
    ))
    print("")

    sent = 0
    failed = 0
    for visitor_index in range(1, args.visitors + 1):
        if args.dry_run:
            print(yellow_text(
                f"(dry-run) visitor {visitor_index}/{args.visitors}: would create a visitor and send "
                f"{args.messages_per_visitor} message(s) starting with {args.text!r}"
            ))
            continue

        email = args.email or f"test+{run_id}-{visitor_index}@mailinator.com"
        phone = args.phone or random.choice(PHONE_POOL)
        profile = {"first_name": args.first_name, "last_name": args.last_name, "email": email, "phone": phone}

        try:
            user_id = create_visitor(base_url)
        except requests.exceptions.RequestException as exc:
            print(red_text(f"visitor {visitor_index}/{args.visitors}: couldn't create visitor - {exc}"))
            failed += args.messages_per_visitor
            continue

        try:
            ws = open_stomp_connection(base_url)
        except Exception as exc:
            print(red_text(f"visitor {visitor_index}/{args.visitors} ({user_id}): couldn't open chat connection - {exc}"))
            failed += args.messages_per_visitor
            continue

        print(cyan_text(f"visitor {visitor_index}/{args.visitors}: {user_id}"))
        try:
            for message_index in range(1, args.messages_per_visitor + 1):
                text = args.text if args.messages_per_visitor == 1 else f"{args.text} ({message_index}/{args.messages_per_visitor})"
                try:
                    reply = send_chat_message(
                        ws, base_url, args.company_id, user_id, text,
                        first_message=(message_index == 1), profile=profile,
                    )
                    sent += 1
                    suffix = " (got a reply)" if reply else ""
                    print(green_text(f"  Sent {message_index}/{args.messages_per_visitor}: {text!r}{suffix}"))
                except Exception as exc:
                    failed += 1
                    print(red_text(f"  Failed {message_index}/{args.messages_per_visitor}: {exc}"))
                if message_index < args.messages_per_visitor:
                    time.sleep(args.delay)
        finally:
            try:
                ws.close()
            except Exception:
                pass

        if visitor_index < args.visitors:
            time.sleep(args.delay)

    if not args.dry_run:
        print("")
        print(cyan_text(f"Done. Sent: {sent}, Failed: {failed}"))


if __name__ == "__main__":
    main()
