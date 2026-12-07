"""Send test emails from a Gmail account into each client's email channel.

For every selected client, N emails (default 5) are sent to that client's
inbound address, so you can check that they arrive and get routed in Zangezor.

Each client's inbound address comes from the config:
    clients.<client>.email.inbound_address   (one address or a list)

Setup (Gmail app password: Google Account -> Security -> 2-Step Verification
-> App passwords):
    $env:GMAIL_ADDRESS = "you@gmail.com"
    $env:GMAIL_APP_PASSWORD = "abcd efgh ijkl mnop"

Dummy senders (--senders N) use Gmail plus addresses: you+customer1@gmail.com,
you+customer2@gmail.com, ... Each one must be added once in Gmail -> Settings ->
Accounts -> "Send mail as", otherwise Gmail rewrites From to your main address.

Usage:
    python scripts/send_test_emails.py                       # every client with an inbound address
    python scripts/send_test_emails.py --clients newhzor,ameria
    python scripts/send_test_emails.py --clients newhzor --to support@example.com
    python scripts/send_test_emails.py --count 10 --delay 3
    python scripts/send_test_emails.py --clients imagine --senders 5   # each email from a different dummy customer
    python scripts/send_test_emails.py --dry-run
"""

import argparse
import csv
import io
import json
import os
import smtplib
import struct
import sys
import time
import zlib
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.helpers.log_colors import cyan_text, green_text, red_text, yellow_text

GMAIL_SMTP_HOST = "smtp.gmail.com"
GMAIL_SMTP_PORT = 465
CONFIG_CANDIDATES = [
    Path("tests/config/test_config.local.json"),
    Path("tests/config/test_config.json"),
]


def _require_env(name):
    value = os.getenv(name, "").strip()
    if not value:
        print(red_text(f"Missing required environment variable: {name}"))
        sys.exit(1)
    return value


def load_clients():
    override = os.getenv("TEST_CONFIG_PATH")
    candidates = [Path(override)] if override else CONFIG_CANDIDATES
    for path in candidates:
        if path.is_file():
            # utf-8-sig accepts regular UTF-8 and transparently removes an editor-added BOM.
            with path.open(encoding="utf-8-sig") as f:
                return json.load(f).get("clients", {})
    print(red_text(f"No config file found. Looked in: {', '.join(str(p) for p in candidates)}"))
    sys.exit(1)


def resolve_targets(clients, selected, to_override):
    """Return a list of (client_name, recipient) pairs."""
    names = selected or list(clients.keys())
    targets = []
    for name in names:
        if name not in clients:
            print(red_text(f"Client '{name}' not found in config. Available: {', '.join(clients)}"))
            sys.exit(1)
        recipients = to_override or clients[name].get("email", {}).get("inbound_address", [])
        if isinstance(recipients, str):
            recipients = [recipients]
        if recipients:
            targets.extend((name, recipient) for recipient in recipients)
        elif selected:
            print(red_text(f"Client '{name}' has no email.inbound_address in config; use --to."))
            sys.exit(1)
        else:
            print(yellow_text(f"Skipping '{name}': no email.inbound_address in config."))
    if not targets:
        print(red_text("Nothing to send. Add clients.<client>.email.inbound_address or use --clients/--to."))
        sys.exit(1)
    return targets


def dummy_sender(address, number):
    """Return (display_name, address) for dummy customer N as a Gmail plus address."""
    local, _, domain = address.partition("@")
    return f"Test Customer {number}", f"{local}+customer{number}@{domain}"


def _png_chunk(chunk_type, data):
    return (
        struct.pack(">I", len(data))
        + chunk_type
        + data
        + struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF)
    )


def generate_test_png(width=240, height=140):
    """A small, valid PNG built by hand (no Pillow/imaging dependency) - a
    plain gradient, just so there's a real photo attachment to check the
    client renders/downloads correctly, not blank content pretending to be
    an image."""
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type: none, required once per scanline
        for x in range(width):
            raw += bytes((int(255 * x / width), int(255 * y / height), 180))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n"
    png += _png_chunk(b"IHDR", ihdr)
    png += _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    png += _png_chunk(b"IEND", b"")
    return png


def generate_test_csv():
    """Deliberately includes awkward content (unicode, a quoted comma, an
    apostrophe, a zero amount) - the point is checking the client's CSV
    handling doesn't choke on real-world messiness, not just a clean file."""
    rows = [
        ["Order ID", "Customer", "Amount (EUR)", "Status", "Notes"],
        ["10234", "O'Connell & Sons", "1,249.00", "Paid", "Rush delivery"],
        ["10235", "Müller GmbH", "89.50", "Pending", "Awaiting PO confirmation"],
        ["10236", "深圳科技有限公司", "3,002.75", "Paid", "Unicode test: 测试"],
        ["10237", 'Test "Quoted" Co.', "0.00", "Refunded", "Comma, inside, field"],
    ]
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    return buf.getvalue()


def generate_big_csv(size_mb):
    """A CSV padded with repeated realistic-looking rows until it reaches
    roughly size_mb megabytes - for checking how the client's email channel
    handles a genuinely large attachment (slow processing, a hard size
    limit, a timeout, silent truncation, ...) rather than the small sample
    CSV above."""
    target_bytes = int(size_mb * 1024 * 1024)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Row ID", "Customer", "Amount (EUR)", "Status", "Notes"])
    row_index = 1
    while buf.tell() < target_bytes:
        writer.writerow([
            row_index, f"Test Customer {row_index}", f"{row_index * 1.5:.2f}",
            "Paid" if row_index % 2 else "Pending",
            "Filler text to pad this row out to a realistic width for a big-file test " * 2,
        ])
        row_index += 1
    return buf.getvalue()


def build_rich_html(client_name, index, count, run_id):
    return f"""\
<html>
  <body style="font-family: Arial, Helvetica, sans-serif; color: #263746;">
    <h1 style="font-size: 32px; color: #17324D; margin-bottom: 4px;">
      Styled Test Email {index}/{count}
    </h1>
    <p>This is a <b>bold</b> styled test for client <b>{client_name}</b> (run <b>{run_id}</b>).</p>
    <p style="font-size: 24px; font-weight: bold; color: #197C82;">
      Large bold text line - checking font-size handling
    </p>
    <ol>
      <li>First numbered item</li>
      <li>Second numbered item with <b>bold</b> text</li>
      <li>Third item with <i>italic</i> text</li>
    </ol>
    <p>A photo and a CSV are attached to this email.</p>
    <p style="color: #66717D; font-size: 11px;">
      Sent at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
    </p>
  </body>
</html>
"""


def build_message(sender, recipient, client_name, index, count, run_id, rich=False, big_file_mb=None):
    message = EmailMessage()
    message["From"] = formataddr(sender)
    message["To"] = recipient
    message["Subject"] = f"[Automation {run_id}] {client_name} test email {index}/{count}"
    plain = (
        f"Automated test email {index} of {count} for client '{client_name}'.\n"
        f"Run ID: {run_id}\n"
        f"Sent at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
    )
    message.set_content(plain)

    if rich:
        # set_content() + add_alternative() + add_attachment(), in that
        # order, is the standard EmailMessage pattern for plain-text
        # fallback + HTML + attachments - it builds the correct multipart/
        # alternative-inside-multipart/mixed structure automatically, no
        # manual MIME needed.
        message.add_alternative(build_rich_html(client_name, index, count, run_id), subtype="html")
        message.add_attachment(
            generate_test_png(), maintype="image", subtype="png", filename=f"test-photo-{run_id}.png"
        )
        message.add_attachment(
            generate_test_csv().encode("utf-8"), maintype="text", subtype="csv", filename=f"test-data-{run_id}.csv"
        )

    if big_file_mb:
        big_csv = generate_big_csv(big_file_mb).encode("utf-8")
        message.add_attachment(
            big_csv, maintype="text", subtype="csv",
            filename=f"big-test-file-{big_file_mb}mb-{run_id}.csv",
        )

    return message


def connect_smtp(sender, password):
    smtp = smtplib.SMTP_SSL(GMAIL_SMTP_HOST, GMAIL_SMTP_PORT, timeout=30)
    smtp.login(sender, password)
    return smtp


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--clients", default="", help="Comma-separated client names (default: all with an inbound address)")
    parser.add_argument("--to", default="", help="Override recipient address(es), comma-separated, for every selected client")
    parser.add_argument("--count", type=int, default=5, help="Emails to send per client (default: 5)")
    parser.add_argument(
        "--start-index", type=int, default=1,
        help="Resume a partial run: skip to this index (1-based) instead of starting at 1 - e.g. "
        "after a run sent 1-75 of --count 200 before the connection dropped, pass --start-index 76 "
        "to send only 76-200 without resending what already went out. Subject lines/attachments "
        "still say 'N/<count>' using the original --count, so they read as part of the same batch.",
    )
    parser.add_argument("--senders", type=int, default=0, help="Rotate through N dummy plus-address senders (default: 0 = your own address)")
    parser.add_argument("--delay", type=float, default=2.0, help="Seconds between emails (default: 2)")
    parser.add_argument(
        "--reconnect-every", type=int, default=40,
        help="Proactively reconnect to Gmail's SMTP server after this many sends in a run "
        "(default: 40). Gmail has been observed to silently drop a long-lived SMTP session after "
        "roughly 70-100 messages on one connection (seen as 'Connection unexpectedly closed', "
        "then every further send failing with 'please run connect() first' since the old code "
        "never reconnected) - periodic reconnects keep each session short enough to avoid that. "
        "Set to 0 to disable proactive reconnects (reactive reconnect-on-failure still applies).",
    )
    parser.add_argument(
        "--rich", action="store_true",
        help="Send styled HTML (big bold heading, numbered list) with a generated test photo "
        "(PNG) and CSV attached, instead of a plain-text body - for checking how the client's "
        "email channel renders/handles formatting and attachments.",
    )
    parser.add_argument(
        "--big-file-mb", type=float, default=None,
        help="Attach a generated CSV of roughly this many megabytes - for checking how the "
        "client's email channel handles a large attachment (slow processing, a hard size limit, "
        "silent truncation, ...). Gmail itself caps total message size around 25MB, so anything "
        "above roughly 18MB of raw attachment data will likely fail to send at all - that's a "
        "real Gmail limit, not a bug here.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print what would be sent without sending")
    return parser.parse_args()


def main():
    args = parse_args()
    selected = [name.strip() for name in args.clients.split(",") if name.strip()]
    to_override = [address.strip() for address in args.to.split(",") if address.strip()]
    targets = resolve_targets(load_clients(), selected, to_override)

    if args.big_file_mb and args.big_file_mb > 18:
        print(yellow_text(
            f"--big-file-mb {args.big_file_mb} is above Gmail's real ~18MB raw-attachment limit "
            "(25MB total message size, minus ~33% base64 overhead) - sending will likely fail "
            "with an SMTP error. That's expected, not a bug here, if that's what you're testing."
        ))

    sender = os.getenv("GMAIL_ADDRESS", "").strip() or ("<dry-run>" if args.dry_run else _require_env("GMAIL_ADDRESS"))
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    if args.senders > 0:
        senders = [dummy_sender(sender, number) for number in range(1, args.senders + 1)]
    else:
        senders = [("", sender)]
    print(cyan_text(f"Run {run_id}: {args.count} email(s) per recipient from {len(senders)} sender(s)"))
    print("")

    smtp = None
    password = None
    if not args.dry_run:
        password = _require_env("GMAIL_APP_PASSWORD").replace(" ", "")
        try:
            smtp = connect_smtp(sender, password)
        except smtplib.SMTPAuthenticationError:
            print(red_text("Gmail login failed. Check GMAIL_ADDRESS and that GMAIL_APP_PASSWORD is an app password."))
            sys.exit(1)

    if args.start_index > 1:
        print(yellow_text(f"--start-index {args.start_index} - resuming, skipping 1-{args.start_index - 1}"))

    sent = 0
    failed = 0
    sends_this_connection = 0
    try:
        for client_name, recipient in targets:
            print(cyan_text(f"{client_name} -> {recipient}"))
            for index in range(args.start_index, args.count + 1):
                from_address = senders[(index - 1) % len(senders)]
                message = build_message(
                    from_address, recipient, client_name, index, args.count, run_id,
                    rich=args.rich, big_file_mb=args.big_file_mb,
                )
                if args.dry_run:
                    print(yellow_text(f"  (dry-run) {message['From']}: {message['Subject']}"))
                    continue

                # Gmail has been observed to silently close a long-lived SMTP
                # session after roughly 70-100 messages on one connection -
                # reconnect proactively every --reconnect-every sends to stay
                # well under that, rather than finding out mid-batch.
                if args.reconnect_every and sends_this_connection >= args.reconnect_every:
                    try:
                        smtp.quit()
                    except Exception:
                        pass
                    smtp = connect_smtp(sender, password)
                    sends_this_connection = 0

                try:
                    smtp.send_message(message)
                    sent += 1
                    sends_this_connection += 1
                    print(green_text(f"  Sent {index}/{args.count} from {from_address[1]}"))
                except (smtplib.SMTPServerDisconnected, smtplib.SMTPException, OSError) as error:
                    # The connection itself died (not just this one message
                    # being rejected) - reconnect once and retry this same
                    # message before counting it as failed. Without this, a
                    # single dropped connection used to fail every remaining
                    # email in the run (confirmed: a 200-email run sent 75,
                    # then failed 76-200 with "please run connect() first"
                    # because the old code never reconnected).
                    print(yellow_text(f"  Connection issue ({error}) - reconnecting and retrying..."))
                    try:
                        smtp = connect_smtp(sender, password)
                        sends_this_connection = 0
                        smtp.send_message(message)
                        sent += 1
                        sends_this_connection += 1
                        print(green_text(f"  Sent {index}/{args.count} from {from_address[1]} (after reconnect)"))
                    except (smtplib.SMTPException, OSError) as retry_error:
                        failed += 1
                        print(red_text(f"  Failed {index}/{args.count}: {retry_error}"))
                if index < args.count:
                    time.sleep(args.delay)
            print("")
    finally:
        if smtp:
            try:
                smtp.quit()
            except Exception:
                pass

    if not args.dry_run:
        print(cyan_text(f"Done. Sent: {sent}, Failed: {failed}"))


if __name__ == "__main__":
    main()
