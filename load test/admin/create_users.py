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
import csv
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


def get_all_skills(session, base_url):
    resp = session.get(f"{base_url}/public/skills/getAllSkills", timeout=20)
    resp.raise_for_status()
    return {s["name"]: s for s in (resp.json().get("data") or [])}


def _assign_skills_and_publish(session, base_url, target_user_id, target_username, skill_ids):
    # Same pattern confirmed on cc.imagine.ie (../admin/create_imagine_users.py) -
    # one call per skill, then a single publish. /public/user-skills/save and
    # /public/v2/user-mgmt/publishSkillChanges are platform-level endpoints,
    # not company-specific, and /public/skills/getAllSkills is confirmed
    # present on kubestg1 too (real captured traffic), so this is the same
    # flow, just against kubestg1 instead of cc.imagine.ie.
    assigned = 0
    for skill_id in skill_ids:
        r = session.post(
            f"{base_url}/public/user-skills/save",
            json={"userId": target_user_id, "skill": {"id": skill_id}, "grade": 1, "isMain": False},
            timeout=30,
        )
        body = r.json() if r.content else {}
        if body.get("ok", True):
            assigned += 1
        else:
            log(f"  ({target_username}) skill id {skill_id} -> not ok: {body.get('data')}")

    if assigned:
        r = session.post(f"{base_url}{USER_MGMT}/publishSkillChanges", json={"userNames": [target_username]}, timeout=30)
        body = r.json() if r.content else {}
        if not body.get("ok", True):
            log(f"  ({target_username}) publishSkillChanges -> not ok: {body.get('data')}")

    return assigned


def add_named_skills(session, base_url, username, skill_names, all_skills, dry_run):
    """Adds specific named skills to an already-existing user and publishes -
    for rolling a skill out to everyone regardless of how they were created.
    Only skips a skill the user already has; ported as-is from
    ../admin/create_imagine_users.py."""
    existing = get_user(session, base_url, username)
    if existing is None:
        return False, "doesn't exist - this mode never creates a user, only skips/fails"

    current_skill_ids = {s["id"] for s in (existing.get("skills") or [])}
    missing_names = [s for s in skill_names if s not in all_skills]
    if missing_names:
        log(f"  ({username}) unknown skill name(s), skipped: {missing_names}")

    to_add = [
        all_skills[name]["id"] for name in skill_names
        if name in all_skills and all_skills[name]["id"] not in current_skill_ids
    ]
    already_had = len(skill_names) - len(missing_names) - len(to_add)

    if not to_add:
        return True, f"already has all requested skill(s) ({already_had} already present) - nothing to add"

    if dry_run:
        return True, f"DRY RUN - would add {len(to_add)} skill(s) ({already_had} already present)"

    assigned = _assign_skills_and_publish(session, base_url, existing["id"], username, to_add)
    return True, f"{assigned}/{len(to_add)} new skill(s) added and published ({already_had} already present)"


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
    parser.add_argument("--source", help="Existing username to duplicate from, e.g. test_admin_1. Required unless --add-skills is used.")
    parser.add_argument("--start", type=int, help="First N in test_admin_N to create. Required unless --add-skills is used.")
    parser.add_argument("--end", type=int, help="Last N in test_admin_N to create (inclusive). Required unless --add-skills is used.")
    parser.add_argument("--password", default="Test12345", help="Password for new users (default: Test12345, matching existing accounts)")
    parser.add_argument("--email-domain", default="mailinator.com", help="Domain for new users' emails (default: mailinator.com - see module docstring)")
    parser.add_argument("--start-extension", type=int, help="Extension to attach to the first new user - increments by 1 per user after that (e.g. 1032 for test_admin_13, 1033 for test_admin_14, ...). Required unless --add-skills is used.")
    parser.add_argument(
        "--add-skills", default=None,
        help="Comma-separated skill names (e.g. email_queue,chat_queue) to add to each already-"
        "existing user in --usernames/--usernames-file and publish - no creation, no extension "
        "changes. Only adds skills the user doesn't already have. Doesn't need --source/--start/"
        "--end/--start-extension.",
    )
    parser.add_argument(
        "--usernames", default=None,
        help="Comma-separated exact usernames to process - used with --add-skills.",
    )
    parser.add_argument(
        "--usernames-file", default=None,
        help="Path to a CSV like ../data/101users.csv (username,password per line, no header) - "
        "every username in the first column is processed. Used with --add-skills, as an "
        "alternative to --usernames for a large/existing roster.",
    )
    parser.add_argument("--live", action="store_true", help="Actually create users (default: dry run only)")
    args = parser.parse_args()

    if args.add_skills:
        if not args.usernames and not args.usernames_file:
            raise SystemExit("--usernames or --usernames-file is required with --add-skills")
    else:
        if not args.source or args.start is None or args.end is None or args.start_extension is None:
            raise SystemExit("--source, --start, --end, and --start-extension are required unless --add-skills is used")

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

    if args.add_skills:
        if args.usernames_file:
            usernames = []
            with open(args.usernames_file, newline="", encoding="utf-8-sig") as f:
                for row in csv.reader(f):
                    if row and row[0].strip():
                        usernames.append(row[0].strip())
        else:
            usernames = [u.strip() for u in args.usernames.split(",") if u.strip()]
        skill_names = [s.strip() for s in args.add_skills.split(",") if s.strip()]
        all_skills = get_all_skills(session, base_url)
        ok_count = 0
        fail_count = 0
        for i, username in enumerate(usernames):
            try:
                ok, note = add_named_skills(session, base_url, username, skill_names, all_skills, dry_run=not args.live)
            except requests.exceptions.RequestException as exc:
                ok, note = False, f"network error, skipping this user: {exc}"
            status = "OK" if ok else "FAIL"
            log(f"[{i + 1}/{len(usernames)}] {username}: {status} - {note}")
            if ok:
                ok_count += 1
            else:
                fail_count += 1
            time.sleep(0.2)

        log(f"\nDone. {ok_count} ok, {fail_count} failed.")
        sys.exit(1 if fail_count else 0)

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
