"""Bulk-creates users on cc.imagine.ie's "Between" platform from a real
staff roster CSV (columns: Agent,UserName,Password,Encoded pass,Team,
Function,Location,Role,Skills) - ported from a real captured admin-ui
session (2026-09-28, see ../capture/captured_traffic.jsonl) against
cc.imagine.ie. Team assignment is intentionally NOT handled here - teams
don't exist yet on this environment and are being set up manually,
separately (per instruction). This script only does: create user, attach
an extension, assign skills.

Confirmed flow (different from ../admin/create_users.py's kubestg1 flow -
that one clones via /duplicate with skills bundled into the user object;
this one creates from scratch via /save with skills assigned one call at a
time):
  1. POST /public/v2/user-mgmt/save            - {username, fullName, email,
                                                   password, roles:[{...}], id:0}
  2. GET  /public/v2/user-mgmt/get/<username>   - fetch the real created record
  3. GET  /public/v2/user-mgmt/getActiveAvailableExtensions - free pool
  4. POST /public/v2/user-mgmt/updateGeneralConfig - attach a chosen
     extension (fetched object with extension/attachedExtension/
     extensionAttachmentEnabled swapped in - same pattern as kubestg1's
     create_users.py)
  5. POST /public/user-skills/save              - {userId, skill:{id},
     grade:1, isMain:false}, once per skill name in the CSV's Skills column
     (looked up by name against /public/skills/getAllSkills - confirmed
     the CSV's skill names, e.g. FTTH/5G_OUTDOOR/CUSTOMER_CARE, match real
     skill names already configured on this environment)

Auth: same mechanism as ../admin/create_users.py - real login via
/auth/doLogin (username/password/companyShortName="cc" form body) grabs the
"authkey" response header, sent back as "accesstoken" on every call, plus
"user"/"owner" ("cc") headers.

Roles: the CSV's Role column already holds the real backend role name
(ROLE_CALLCENTER_AGENT id 22, ROLE_CALLCENTER_SUPERVISOR id 23 - confirmed
via GET /callcenter-auth/external/rest/v2/role-mgmt/getAllRoles/true).
Looked up by name at runtime, not hardcoded, in case ids ever change.

Email: the CSV has no email column, and the one real user created manually
during capture (test_admin_00) used its own username as the email value
with no validation enforced - this script follows that same confirmed-
working precedent by default (email = username); pass --email-domain to
instead use <username>@domain.

The CSV itself contains real plaintext passwords for real staff - keep it
out of the repo (this script takes --csv as a path, so it can live
anywhere on disk, e.g. Downloads, and never needs to be committed).

Usage:
    $env:LOAD_TEST_BASE_URL = "https://cc.imagine.ie"
    $env:ADMIN_USERNAME = "meri_admin1"
    $env:ADMIN_PASSWORD = "..."
    # dry run first - creates nothing:
    ..\\..\\.venv\\Scripts\\python.exe create_imagine_users.py --csv "C:\\path\\to\\roster.csv" --start-extension 1000
    # then for real:
    ..\\..\\.venv\\Scripts\\python.exe create_imagine_users.py --csv "C:\\path\\to\\roster.csv" --start-extension 1000 --live
"""

import argparse
import csv
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

USER_MGMT = "/public/v2/user-mgmt"


def log(msg):
    print(f"[create_imagine_users] {msg}")


def login(base_url, username, password, company_short_name):
    resp = requests.post(
        f"{base_url}/auth/doLogin",
        data={"username": username, "password": password, "companyShortName": company_short_name},
        timeout=20,
    )
    resp.raise_for_status()
    token = resp.headers.get("authkey")
    if not token:
        raise SystemExit(f"login as {username!r} did not return an authkey header - wrong credentials?")
    return token


def get_user(session, base_url, username):
    resp = session.get(f"{base_url}{USER_MGMT}/get/{username}", timeout=30)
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


def get_all_roles(session, between_base_url):
    # /callcenter-auth/... lives on a *different* host than /public/... -
    # confirmed from the capture: "between-cc.imagine.ie", not
    # "cc.imagine.ie". See between_base_url in main().
    resp = session.get(f"{between_base_url}/callcenter-auth/external/rest/v2/role-mgmt/getAllRoles/true", timeout=20)
    resp.raise_for_status()
    return {r["name"]: r for r in (resp.json().get("data") or [])}


def get_all_skills(session, base_url):
    resp = session.get(f"{base_url}/public/skills/getAllSkills", timeout=20)
    resp.raise_for_status()
    return {s["name"]: s for s in (resp.json().get("data") or [])}


def read_roster(csv_path):
    # Excel on Windows commonly saves CSVs as Windows-1252, not UTF-8 (the
    # source file has real non-ASCII characters in a few names, e.g. an
    # accented letter in "Lauren Gaynor" - those showed up as literal "?"
    # replacement characters in the pasted CSV text, confirming this).
    # Try utf-8-sig first (in case it really is UTF-8), then cp1252, then
    # fall back to latin-1, which can't fail - it maps every byte 1:1 so
    # nothing raises, worst case a character looks slightly off rather than
    # crashing the whole run.
    text = None
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = Path(csv_path).read_text(encoding=encoding)
            break
        except UnicodeDecodeError:
            continue
    rows = []
    for row in csv.DictReader(text.splitlines()):
        username = (row.get("UserName") or "").strip()
        if not username:
            continue  # skips the trailing blank rows in the source file
        rows.append(row)
    return rows


def create_one(session, base_url, row, email_domain, roles_by_name, all_skills, target_extension, claimed_extensions, dry_run):
    username = row["UserName"].strip()
    full_name = row["Agent"].strip()
    password = row["Password"].strip()
    role_name = row["Role"].strip()
    skill_names = [s.strip() for s in (row.get("Skills") or "").split(",") if s.strip()]
    email = f"{username}@{email_domain}" if email_domain else username

    role = roles_by_name.get(role_name)
    if role is None:
        return False, f"unknown role {role_name!r} - not in this environment's role list"

    existing = get_user(session, base_url, username)
    # "exists" alone isn't "done" - a prior run can crash (e.g. a network
    # timeout) after /save succeeded but before the extension got attached,
    # leaving a real, half-configured user behind (confirmed: lauren.gaynor
    # existed with extension=None, 0 skills after exactly this happened).
    # Only skip if they're actually fully set up; otherwise resume from
    # here instead of re-creating (which would just fail as a duplicate).
    fully_configured = existing is not None and existing.get("attachedExtension") is not None
    if fully_configured:
        return True, "already exists and fully configured - skipped"

    if dry_run:
        action = "would resume configuring" if existing is not None else "would create"
        return True, (
            f"DRY RUN - {action} {username!r} ({full_name}), role {role_name}, "
            f"{len(skill_names)} skill(s), extension {target_extension}"
        )

    if existing is not None:
        log(f"  ({username}) already exists but incomplete (no extension) - resuming setup")
        created = existing
    else:
        save_payload = {
            "id": 0,
            "username": username,
            "fullName": full_name,
            "email": email,
            "password": password,
            "roles": [role],
        }
        resp = session.post(f"{base_url}{USER_MGMT}/save", json=save_payload, timeout=30)
        resp.raise_for_status()
        if not resp.json().get("ok"):
            return False, f"save call didn't report ok: {resp.text[:300]}"

        created = get_user(session, base_url, username)
        if created is None:
            return False, "save succeeded but couldn't fetch the new user back"

    # Attach an extension - same reasoning as ../admin/create_users.py: only
    # trust getActiveAvailableExtensions, never blindly increment, since a
    # number that's actually already taken must fail loudly, not collide.
    available = get_available_extensions(session, base_url)
    match = next((e for e in available if e.get("extension") == str(target_extension)), None)
    if match is None:
        return False, (
            f"extension {target_extension} isn't in the available pool (already taken, or "
            "doesn't exist) - user was created but has no extension"
        )
    if match["id"] in claimed_extensions:
        return False, (
            f"extension {target_extension} was already claimed earlier in this run - "
            "user was created but has no extension"
        )
    claimed_extensions.add(match["id"])
    created["extension"] = match["extension"]
    created["attachedExtension"] = match
    created["extensionAttachmentEnabled"] = False
    r = session.post(f"{base_url}{USER_MGMT}/updateGeneralConfig", json=created, timeout=30)
    body = r.json() if r.content else {}
    if not body.get("ok", True):
        log(f"  ({username}) updateGeneralConfig -> not ok: {body.get('data')}")

    # Assign skills - one call per skill (confirmed from the real capture,
    # not a bulk array the way kubestg1's duplicate() payload works).
    missing = [s for s in skill_names if s not in all_skills]
    if missing:
        log(f"  ({username}) unknown skill name(s), skipped: {missing}")
    assigned = 0
    for skill_name in skill_names:
        skill = all_skills.get(skill_name)
        if skill is None:
            continue
        r = session.post(
            f"{base_url}/public/user-skills/save",
            json={"userId": created["id"], "skill": {"id": skill["id"]}, "grade": 1, "isMain": False},
            timeout=30,
        )
        body = r.json() if r.content else {}
        if body.get("ok", True):
            assigned += 1
        else:
            log(f"  ({username}) skill {skill_name!r} -> not ok: {body.get('data')}")

    # Assigned skills don't take effect until published to the routing
    # engine (confirmed from the real capture - this call happened right
    # after the skill saves in the manual test_admin_00 session; without
    # it, assigned skills may not actually be usable for call routing).
    if assigned:
        r = session.post(f"{base_url}{USER_MGMT}/publishSkillChanges", json={"userNames": [username]}, timeout=30)
        body = r.json() if r.content else {}
        if not body.get("ok", True):
            log(f"  ({username}) publishSkillChanges -> not ok: {body.get('data')}")

    return True, (
        f"created, role {role_name}, extension {match['extension']}, "
        f"{assigned}/{len(skill_names)} skill(s) assigned and published"
    )


def _assign_skills_and_publish(session, base_url, target_user_id, target_username, skill_ids):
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


def add_skills_only(session, base_url, row, all_skills, dry_run):
    """For users that already exist with an extension (set up manually,
    outside this script) - assigns skills from the CSV's Skills column and
    publishes them, same as the tail end of create_one(), but touches
    nothing else: no /save, no extension attach. Fails clearly if the user
    doesn't exist rather than creating them - this mode is only for
    finishing skills on already-real accounts."""
    username = row["UserName"].strip()
    skill_names = [s.strip() for s in (row.get("Skills") or "").split(",") if s.strip()]

    existing = get_user(session, base_url, username)
    if existing is None:
        return False, "doesn't exist - skills-only mode never creates a user, only skips/fails"
    if existing.get("skills"):
        return True, f"already has {len(existing['skills'])} skill(s) - skipped (not re-assigning)"
    if existing.get("attachedExtension") is None:
        log(f"  ({username}) note: no extension attached yet - assigning skills anyway, as asked")

    if dry_run:
        return True, f"DRY RUN - would assign {len(skill_names)} skill(s) to existing user {username!r}"

    missing = [s for s in skill_names if s not in all_skills]
    if missing:
        log(f"  ({username}) unknown skill name(s), skipped: {missing}")
    skill_ids = [all_skills[s]["id"] for s in skill_names if s in all_skills]
    assigned = _assign_skills_and_publish(session, base_url, existing["id"], username, skill_ids)

    return True, f"{assigned}/{len(skill_names)} skill(s) assigned and published (nothing else touched)"


def clone_skills(session, base_url, target_username, reference_username, force, dry_run):
    """For a user with no CSV row at all (not in the roster, so there's no
    known skill list to look up) - copies whatever skills the reference
    user *actually has right now* (their live current state, not the CSV -
    this reflects whatever really ended up assigned to them, including any
    earlier failures/retries) onto the target. Both users must already
    exist; nothing else about either of them is touched.

    force=True bypasses the "already has skills" skip - for a genuine
    position change (e.g. moved from First Line to Second Line), where the
    target already has real skills from their old role that need
    replacing, not a redundant re-run to guard against."""
    target = get_user(session, base_url, target_username)
    if target is None:
        return False, f"target {target_username!r} doesn't exist - skipped (this mode never creates a user)"
    if target.get("skills") and not force:
        return True, f"{target_username!r} already has {len(target['skills'])} skill(s) - skipped (not re-cloning, pass --force to override)"
    reference = get_user(session, base_url, reference_username)
    if reference is None:
        return False, f"reference {reference_username!r} doesn't exist - can't clone from them"

    skill_ids = [s["id"] for s in (reference.get("skills") or [])]
    if not skill_ids:
        return False, f"reference {reference_username!r} currently has 0 skills - nothing to clone"

    if dry_run:
        return True, f"DRY RUN - would clone {len(skill_ids)} skill(s) from {reference_username!r} to {target_username!r}"

    assigned = _assign_skills_and_publish(session, base_url, target["id"], target_username, skill_ids)
    return True, f"{assigned}/{len(skill_ids)} skill(s) cloned from {reference_username!r} and published"


def attach_extension_only(session, base_url, username, target_extension, claimed_extensions, dry_run):
    """Attaches an extension to an already-existing user - nothing else
    (no creation, no skills changed). Built for re-attaching extensions
    after a bulk removal: every known user (CSV roster or not) needs one,
    regardless of where their account came from. Also republishes skill
    changes afterward even though no skill changed, since that's the only
    "publish" endpoint this environment has, and it's a harmless no-op
    confirm for whatever skills the user already has."""
    existing = get_user(session, base_url, username)
    if existing is None:
        return False, "doesn't exist - this mode never creates a user, only skips/fails"
    if existing.get("attachedExtension") is not None:
        return True, f"already has extension {existing['extension']} - skipped"

    available = get_available_extensions(session, base_url)
    match = next((e for e in available if e.get("extension") == str(target_extension)), None)
    if match is None:
        return False, f"extension {target_extension} isn't in the available pool (already taken, or doesn't exist)"
    if match["id"] in claimed_extensions:
        return False, f"extension {target_extension} was already claimed earlier in this run"

    if dry_run:
        return True, f"DRY RUN - would attach extension {target_extension} to {username!r}"

    claimed_extensions.add(match["id"])
    existing["extension"] = match["extension"]
    existing["attachedExtension"] = match
    existing["extensionAttachmentEnabled"] = False
    r = session.post(f"{base_url}{USER_MGMT}/updateGeneralConfig", json=existing, timeout=30)
    body = r.json() if r.content else {}
    if not body.get("ok", True):
        return False, f"updateGeneralConfig -> not ok: {body.get('data')}"

    r = session.post(f"{base_url}{USER_MGMT}/publishSkillChanges", json={"userNames": [username]}, timeout=30)
    body = r.json() if r.content else {}
    if not body.get("ok", True):
        log(f"  ({username}) publishSkillChanges -> not ok: {body.get('data')}")

    return True, f"extension {match['extension']} attached and published"


def add_named_skills(session, base_url, username, skill_names, all_skills, dry_run):
    """Adds specific named skills (not from a CSV row) to an already-
    existing user and publishes - for a skill that needs rolling out to
    everyone regardless of their original role/CSV data (e.g. a new
    company-wide queue skill). Only skips a skill the user already has;
    any skills they don't yet have from the requested list still get
    added, unlike add_skills_only's all-or-nothing existing-skills check."""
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", default=None, help="Path to the roster CSV (Agent,UserName,Password,...,Role,Skills columns) - required unless --clone-from is used")
    parser.add_argument("--company-short-name", default="cc", help="companyShortName for login (default: cc, confirmed for cc.imagine.ie)")
    parser.add_argument(
        "--email-domain", default=None,
        help="If set, emails become <username>@domain; default: email = username, matching the real "
        "precedent captured for this environment (no email column in the CSV, no validation enforced)",
    )
    parser.add_argument(
        "--start-extension", type=int, default=None,
        help="Extension for the first created user - increments by 1 per user after that. "
        "Required unless --skills-only is set.",
    )
    parser.add_argument(
        "--skills-only", action="store_true",
        help="For users that already exist with an extension (set up manually) - only assigns/"
        "publishes skills from the CSV, no --start-extension needed, never creates a user or "
        "touches their extension.",
    )
    parser.add_argument("--from-username", default=None, help="Skip rows before this UserName in the CSV - starts (inclusive) from here")
    parser.add_argument("--limit", type=int, default=None, help="Process at most this many rows after --from-username (e.g. 1, to validate a single user first)")
    parser.add_argument(
        "--usernames", default=None,
        help="Comma-separated exact UserNames to process (with --skills-only or --extensions-only) "
        "- use instead of --from-username/--limit when the target users aren't a contiguous block "
        "in the CSV (e.g. eric.davoodian is nowhere near the other 11 already-set-up users in "
        "file order), and REQUIRED for --extensions-only (order given = extension assignment "
        "order, starting at --start-extension). Works for users with no CSV row at all too.",
    )
    parser.add_argument(
        "--extensions-only", action="store_true",
        help="Attach an extension to each already-existing user in --usernames (in the order "
        "given, starting at --start-extension, incrementing by 1) and republish - no creation, "
        "no skill changes. Doesn't need --csv. For re-attaching extensions after a bulk removal, "
        "regardless of whether the user has a CSV row.",
    )
    parser.add_argument(
        "--add-skills", default=None,
        help="Comma-separated skill names to add to each already-existing user in --usernames "
        "(e.g. email_queque,chat_queue) and publish - no creation, no extension changes. Only "
        "adds skills the user doesn't already have. Doesn't need --csv or --start-extension.",
    )
    parser.add_argument(
        "--clone-from", default=None,
        help="Comma-separated target=reference pairs (e.g. grant.mreyan=eric.davoodian,"
        "eva.hovhannisyan=elina.khachatryan) - for users with NO row in the CSV at all (created "
        "outside this script/roster). Copies whatever skills the reference user actually has "
        "right now onto the target and publishes them. Doesn't need --csv, --start-extension, "
        "or --skills-only - it's its own mode. Both users must already exist; nothing else is "
        "touched.",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="With --clone-from: replace a target's skills even if they already have some "
        "(e.g. a genuine position change) instead of skipping them as already-done.",
    )
    parser.add_argument(
        "--between-base-url", default=None,
        help="Base URL for /callcenter-auth/... calls (default: derived by prefixing "
        "'between-' onto LOAD_TEST_BASE_URL's hostname, e.g. https://between-cc.imagine.ie - "
        "confirmed from the real capture; override if that pattern doesn't hold)",
    )
    parser.add_argument("--live", action="store_true", help="Actually create users (default: dry run only)")
    args = parser.parse_args()

    if args.extensions_only:
        if not args.usernames:
            raise SystemExit("--usernames is required with --extensions-only")
        if args.start_extension is None:
            raise SystemExit("--start-extension is required with --extensions-only")
    elif args.add_skills:
        if not args.usernames:
            raise SystemExit("--usernames is required with --add-skills")
    elif not args.clone_from:
        if not args.csv:
            raise SystemExit("--csv is required unless --clone-from, --extensions-only, or --add-skills is used")
        if not args.skills_only and args.start_extension is None:
            raise SystemExit("--start-extension is required unless --skills-only is set")

    base_url = os.environ.get("LOAD_TEST_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        raise SystemExit('Set $env:LOAD_TEST_BASE_URL first, e.g. $env:LOAD_TEST_BASE_URL = "https://cc.imagine.ie"')
    if args.between_base_url:
        between_base_url = args.between_base_url.rstrip("/")
    else:
        parsed = urlsplit(base_url)
        between_base_url = f"{parsed.scheme}://between-{parsed.hostname}"
    log(f"using {between_base_url} for /callcenter-auth/... calls")
    admin_username = os.environ.get("ADMIN_USERNAME", "").strip()
    admin_password = os.environ.get("ADMIN_PASSWORD", "").strip()
    if not admin_username or not admin_password:
        raise SystemExit("Set $env:ADMIN_USERNAME and $env:ADMIN_PASSWORD first (an account with admin/user-management access).")

    if not args.live:
        log("DRY RUN (pass --live to actually create users) - nothing will be created.")

    token = login(base_url, admin_username, admin_password, args.company_short_name)
    session = requests.Session()
    session.headers.update({
        "accesstoken": token,
        "user": admin_username,
        "owner": args.company_short_name,
        "content-type": "application/json",
        "accept": "application/json, text/plain, */*",
    })

    if args.extensions_only:
        usernames = [u.strip() for u in args.usernames.split(",") if u.strip()]
        ok_count = 0
        fail_count = 0
        claimed_extensions = set()
        for offset, username in enumerate(usernames):
            target_extension = args.start_extension + offset
            try:
                ok, note = attach_extension_only(
                    session, base_url, username, target_extension, claimed_extensions, dry_run=not args.live
                )
            except requests.exceptions.RequestException as exc:
                ok, note = False, f"network error, skipping this user: {exc}"
            status = "OK" if ok else "FAIL"
            log(f"[{offset + 1}/{len(usernames)}] {username}: {status} - {note}")
            if ok:
                ok_count += 1
            else:
                fail_count += 1
            time.sleep(0.2)

        log(f"\nDone. {ok_count} ok, {fail_count} failed.")
        sys.exit(1 if fail_count else 0)

    if args.add_skills:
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

    if args.clone_from:
        pairs = []
        for pair in args.clone_from.split(","):
            pair = pair.strip()
            if not pair:
                continue
            if "=" not in pair:
                raise SystemExit(f"--clone-from entry {pair!r} isn't in target=reference form")
            target, reference = (p.strip() for p in pair.split("=", 1))
            pairs.append((target, reference))

        ok_count = 0
        fail_count = 0
        for i, (target, reference) in enumerate(pairs):
            try:
                ok, note = clone_skills(session, base_url, target, reference, args.force, dry_run=not args.live)
            except requests.exceptions.RequestException as exc:
                ok, note = False, f"network error, skipping this user: {exc}"
            status = "OK" if ok else "FAIL"
            log(f"[{i + 1}/{len(pairs)}] {target} <- {reference}: {status} - {note}")
            if ok:
                ok_count += 1
            else:
                fail_count += 1
            time.sleep(0.2)

        log(f"\nDone. {ok_count} ok, {fail_count} failed.")
        sys.exit(1 if fail_count else 0)

    roster = read_roster(args.csv)
    log(f"loaded {len(roster)} user(s) from {args.csv}")

    if args.usernames:
        wanted = {u.strip().lower() for u in args.usernames.split(",") if u.strip()}
        by_username = {r["UserName"].strip().lower(): r for r in roster}
        missing = wanted - by_username.keys()
        if missing:
            raise SystemExit(f"--usernames not found in the CSV: {sorted(missing)}")
        # Preserve the order given in --usernames, not the CSV's file order.
        roster = [by_username[u] for u in [x.strip().lower() for x in args.usernames.split(",") if x.strip()]]
        log(f"--usernames applied - processing {len(roster)} row(s), in the order given")
    else:
        if args.from_username:
            target = args.from_username.strip().lower()
            for i, row in enumerate(roster):
                if row["UserName"].strip().lower() == target:
                    roster = roster[i:]
                    break
            else:
                raise SystemExit(f"--from-username {args.from_username!r} not found in the CSV")
            log(f"starting from {args.from_username!r} - {len(roster)} row(s) remain")

        if args.limit is not None:
            roster = roster[:args.limit]
            log(f"--limit {args.limit} applied - processing {len(roster)} row(s) this run")

    roles_by_name = {} if args.skills_only else get_all_roles(session, between_base_url)
    all_skills = get_all_skills(session, base_url)

    ok_count = 0
    fail_count = 0
    claimed_extensions = set()
    for offset, row in enumerate(roster):
        username = row["UserName"].strip()
        try:
            if args.skills_only:
                ok, note = add_skills_only(session, base_url, row, all_skills, dry_run=not args.live)
            else:
                target_extension = args.start_extension + offset
                ok, note = create_one(
                    session, base_url, row, args.email_domain, roles_by_name, all_skills,
                    target_extension, claimed_extensions, dry_run=not args.live,
                )
        except requests.exceptions.RequestException as exc:
            # A transient network hiccup (timeout, connection reset, ...)
            # must not kill the whole batch (confirmed: this exact thing
            # happened partway through a 37-user run) - log this one user
            # as failed and keep going. Re-running with --from-username on
            # this same user afterward safely resumes (see the
            # fully_configured check in create_one) instead of duplicating
            # whatever already succeeded for them.
            ok, note = False, f"network error, skipping this user: {exc}"
        status = "OK" if ok else "FAIL"
        log(f"[{offset + 1}/{len(roster)}] {username}: {status} - {note}")
        if ok:
            ok_count += 1
        else:
            fail_count += 1
        time.sleep(0.2)

    log(f"\nDone. {ok_count} ok, {fail_count} failed.")
    if fail_count:
        sys.exit(1)


if __name__ == "__main__":
    main()
