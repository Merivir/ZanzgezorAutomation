"""Bulk-creates test_admin_N users via the real admin API - ported from a
real "duplicate user" flow captured through ../capture/listen_with_playwright.py
against the live /admin-ui panel on kubestg1 (2026-09-15). No UI/browser
involved here - user creation is an admin/setup action, not the feature
under load test, so hitting the API directly is fine (unlike call placement,
which always goes through a real UI click - see ../playwright/load_test.py).

Confirmed flow per new user, exactly as the admin-ui itself does it:
  1. GET  /public/v2/user-mgmt/get/<source_username>   - template to clone
  2. POST /public/v2/user-mgmt/duplicate                - id:0, new username/
                                                           password/email,
                                                           everything else
                                                           (skills, extension,
                                                           attachedExtension,
                                                           ...) copied as-is -
                                                           the backend ignores
                                                           the copied id/
                                                           extension/authx2Id
                                                           and assigns its own
                                                           real ones (confirmed:
                                                           the source's id/
                                                           extension/authx2Id
                                                           never matched what
                                                           came back afterward)
  3. GET  /public/v2/user-mgmt/get/<new_username>       - fetch the real
                                                           created record
  4. POST /public/v2/user-mgmt/updateGeneralConfig       - same object, as-is
  5. POST /public/v2/user-mgmt/updateUserDataInMatcher   - best-effort: this
     failed with "The user is not virtual and not logined to publish" in the
     real captured recording too, for this same never-logged-in-yet case -
     not fatal, not something this script caused.
  6. POST /public/v2/user-mgmt/updateUserSkillsInMatcher - same object

Auth: real login via /auth/doLogin (username/password/companyShortName form
body) grabs the "authkey" response header, which then gets sent as the
"accesstoken" request header (a different name - confirmed from the
capture, this admin API calls it that) on every user-mgmt call, along with
"user" (the admin's own username) and "owner" (company short name) headers.

Usage:
    $env:LOAD_TEST_BASE_URL = "https://kubestg1.teamsolutions.am"
    $env:ADMIN_USERNAME = "meri_admin1"
    $env:ADMIN_PASSWORD = "Test12345"
    # dry run first - shows what would happen, creates nothing:
    ..\\..\\.venv\\Scripts\\python.exe create_users.py --source test_admin_1 --start 12 --end 111
    # then for real:
    ..\\..\\.venv\\Scripts\\python.exe create_users.py --source test_admin_1 --start 12 --end 111 --live

New users get password "Test12345" (matching every existing test_admin_*
account in ../data/101users.csv) and email "<username>@mailinator.com" by
default - deliberately NOT "<username>@gmail.com" (which is what the admin-ui
itself defaulted to in the captured recording): a made-up @gmail.com address
either bounces or, worse, might belong to a real stranger who'd receive
whatever gets sent to it. mailinator.com is a catch-all - any address there
just works, publicly viewable, no signup, no risk of hitting a real inbox.
Override with --email-domain if you specifically want to match the admin-ui's
own default instead.
"""

import argparse
import json
import os
import sys
import time

import requests

USER_MGMT = "/public/v2/user-mgmt"


def log(msg):
    print(f"[create_users] {msg}")


def login(base_url, username, password):
    resp = requests.post(
        f"{base_url}/auth/doLogin",
        data={"username": username, "password": password, "companyShortName": "kubestg1"},
        timeout=20,
    )
    resp.raise_for_status()
    token = resp.headers.get("authkey")
    if not token:
        raise SystemExit(f"login as {username!r} did not return an authkey header - wrong credentials?")
    return token


def get_user(session, base_url, username):
    resp = session.get(f"{base_url}{USER_MGMT}/get/{username}", timeout=20)
    if resp.status_code != 200:
        return None
    body = resp.json()
    inner = body.get("data") or {}
    if inner.get("status") != "SUCCESS":
        return None
    return inner.get("data")


def get_available_extensions(session, base_url):
    resp = session.get(f"{base_url}{USER_MGMT}/getActiveAvailableExtensions", timeout=20)
    resp.raise_for_status()
    return resp.json().get("data") or []


def create_one(session, base_url, source_username, new_username, password, email, target_extension, claimed_extensions, dry_run):
    template = get_user(session, base_url, source_username)
    if template is None:
        return False, f"couldn't fetch source template {source_username!r} to clone"

    existing = get_user(session, base_url, new_username)
    if existing is not None:
        return True, "already exists - skipped"

    if dry_run:
        return True, f"DRY RUN - would duplicate {source_username!r} as {new_username!r} (email {email})"

    duplicate_payload = dict(template)
    duplicate_payload["id"] = 0
    duplicate_payload["username"] = new_username
    duplicate_payload["fullName"] = new_username
    duplicate_payload["password"] = password
    duplicate_payload["email"] = email

    resp = session.post(f"{base_url}{USER_MGMT}/duplicate", json=duplicate_payload, timeout=30)
    resp.raise_for_status()
    if not resp.json().get("ok"):
        return False, f"duplicate call didn't report ok: {resp.text[:300]}"

    created = get_user(session, base_url, new_username)
    if created is None:
        return False, "duplicate succeeded but couldn't fetch the new user back"

    # duplicate() just copies the source's own extension/attachedExtension
    # verbatim (it does NOT auto-assign a fresh one, despite what the first
    # captured recording seemed to suggest) - the admin-ui's real "attach an
    # extension" step is a separate pick-from-the-available-pool action that
    # happens client-side before saving. Without this, every new user would
    # collide on the source's extension (confirmed: test_admin_12 came back
    # sharing extension 1020/attachedExtension id 509 with test_admin_1
    # before this fix).
    #
    # target_extension is chosen by the caller (--start-extension + offset,
    # incrementing by 1 per user) rather than just taking whatever
    # getActiveAvailableExtensions returns first - still validated against
    # that pool so a number that's actually already taken fails loudly
    # instead of silently colliding. claimed_extensions tracks ids this run
    # has already handed out, since the pool may not reflect an
    # in-progress batch's still-uncommitted picks.
    available = get_available_extensions(session, base_url)
    match = next((e for e in available if e.get("extension") == str(target_extension)), None)
    if match is None:
        return False, f"extension {target_extension} isn't in the available pool (already taken, or doesn't exist)"
    if match["id"] in claimed_extensions:
        return False, f"extension {target_extension} was already claimed earlier in this run"
    claimed_extensions.add(match["id"])
    created["extension"] = match["extension"]
    created["attachedExtension"] = match
    created["extensionAttachmentEnabled"] = False

    for path in ("updateGeneralConfig", "updateUserDataInMatcher", "updateUserSkillsInMatcher"):
        try:
            r = session.post(f"{base_url}{USER_MGMT}/{path}", json=created, timeout=30)
            body = r.json() if r.content else {}
            if not body.get("ok", True):
                # Known/expected for updateUserDataInMatcher on a fresh,
                # never-logged-in user (confirmed in the real recording too)
                # - log it but don't fail the whole user over it.
                log(f"  ({new_username}) {path} -> not ok: {body.get('data')}")
        except Exception as exc:
            log(f"  ({new_username}) {path} -> request failed: {exc}")

    return True, f"created, extension {match['extension']}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, help="Existing username to duplicate from, e.g. test_admin_1")
    parser.add_argument("--start", type=int, required=True, help="First N in test_admin_N to create")
    parser.add_argument("--end", type=int, required=True, help="Last N in test_admin_N to create (inclusive)")
    parser.add_argument("--password", default="Test12345", help="Password for new users (default: Test12345, matching existing accounts)")
    parser.add_argument("--email-domain", default="mailinator.com", help="Domain for new users' emails (default: mailinator.com - see module docstring)")
    parser.add_argument("--start-extension", type=int, required=True, help="Extension to attach to the first new user - increments by 1 per user after that (e.g. 1032 for test_admin_13, 1033 for test_admin_14, ...)")
    parser.add_argument("--live", action="store_true", help="Actually create users (default: dry run only)")
    args = parser.parse_args()

    base_url = os.environ.get("LOAD_TEST_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        raise SystemExit('Set $env:LOAD_TEST_BASE_URL first, e.g. $env:LOAD_TEST_BASE_URL = "https://kubestg1.teamsolutions.am"')
    admin_username = os.environ.get("ADMIN_USERNAME", "").strip()
    admin_password = os.environ.get("ADMIN_PASSWORD", "").strip()
    if not admin_username or not admin_password:
        raise SystemExit("Set $env:ADMIN_USERNAME and $env:ADMIN_PASSWORD first (an account with admin/user-management access).")

    if not args.live:
        log("DRY RUN (pass --live to actually create users) - nothing will be created.")

    token = login(base_url, admin_username, admin_password)
    session = requests.Session()
    session.headers.update({
        "accesstoken": token,
        "user": admin_username,
        "owner": "kubestg1",
        "content-type": "application/json",
        "accept": "application/json, text/plain, */*",
    })

    ok_count = 0
    fail_count = 0
    claimed_extensions = set()
    for offset, n in enumerate(range(args.start, args.end + 1)):
        new_username = f"test_admin_{n}"
        email = f"{new_username}@{args.email_domain}"
        target_extension = args.start_extension + offset
        ok, note = create_one(
            session, base_url, args.source, new_username, args.password, email,
            target_extension, claimed_extensions, dry_run=not args.live,
        )
        status = "OK" if ok else "FAIL"
        log(f"[{n - args.start + 1}/{args.end - args.start + 1}] {new_username}: {status} - {note}")
        if ok:
            ok_count += 1
        else:
            fail_count += 1
        time.sleep(0.2)  # be a little gentle on the admin API, not a hard requirement

    log(f"\nDone. {ok_count} ok, {fail_count} failed.")
    if fail_count:
        sys.exit(1)


if __name__ == "__main__":
    main()
