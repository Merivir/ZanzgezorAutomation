"""Demo: connect to TestRail and post results for a run, one case at a time.

Each case gets a randomly chosen Passed/Failed result and is pushed to
TestRail immediately after it is "run" -- not batched at the end -- so you
can watch results appear on the run's page live.

Setup:
    $env:TESTRAIL_URL = "https://yourcompany.testrail.io"
    $env:TESTRAIL_EMAIL = "you@example.com"
    $env:TESTRAIL_API_KEY = "your-api-key"
    $env:TESTRAIL_RUN_ID = "123"

Usage:
    python scripts/testrail_demo.py --case-ids 1-17
    python scripts/testrail_demo.py --case-ids C1,C2,C5-C9
    python scripts/testrail_demo.py --case-ids 1-17 --delay 2
    python scripts/testrail_demo.py --case-ids 1-17 --dry-run
"""

import argparse
import os
import random
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.helpers.log_colors import cyan_text, green_text, red_text, yellow_text

STATUS_PASSED = 1
STATUS_FAILED = 5
STATUS_NAMES = {STATUS_PASSED: "Passed", STATUS_FAILED: "Failed"}


class TestRailClient:
    def __init__(self, base_url, email, api_key, timeout=10):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.auth = (email, api_key)
        self.session.headers.update({"Content-Type": "application/json"})

    def add_result_for_case(self, run_id, case_id, status_id, comment=""):
        url = f"{self.base_url}/index.php?/api/v2/add_result_for_case/{run_id}/{case_id}"
        payload = {"status_id": status_id, "comment": comment}
        response = self.session.post(url, json=payload, timeout=self.timeout)
        if not response.ok:
            try:
                detail = response.json().get("error", response.text)
            except ValueError:
                detail = response.text
            raise RuntimeError(f"TestRail API error ({response.status_code}): {detail}")
        return response.json()


def _require_env(name):
    value = os.getenv(name, "").strip()
    if not value:
        print(red_text(f"Missing required environment variable: {name}"))
        sys.exit(1)
    return value


def _parse_case_ids(raw):
    case_ids = []
    for part in raw.split(","):
        part = part.strip().lstrip("Cc")
        if not part:
            continue
        if "-" in part:
            start, end = part.split("-", 1)
            case_ids.extend(range(int(start), int(end) + 1))
        else:
            case_ids.append(int(part))
    if not case_ids:
        print(red_text("No case IDs provided. Use --case-ids 1-17 or --case-ids C1,C2,C3."))
        sys.exit(1)
    return case_ids


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--case-ids",
        default=os.getenv("TESTRAIL_CASE_IDS", ""),
        help="TestRail case IDs, e.g. 1-17 or C1,C2,C5-C9",
    )
    parser.add_argument(
        "--run-id",
        default=os.getenv("TESTRAIL_RUN_ID", ""),
        help="TestRail run ID to post results into",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=1.5,
        help="Seconds to pause between cases, for a watchable live demo (default: 1.5)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be sent without calling the TestRail API",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    case_ids = _parse_case_ids(args.case_ids)

    if args.dry_run:
        client = None
        run_id = args.run_id or "<dry-run>"
    else:
        base_url = _require_env("TESTRAIL_URL")
        email = _require_env("TESTRAIL_EMAIL")
        api_key = _require_env("TESTRAIL_API_KEY")
        run_id = (args.run_id.strip() or _require_env("TESTRAIL_RUN_ID")).lstrip("Rr")
        client = TestRailClient(base_url, email, api_key)

    print(cyan_text(f"TestRail demo run: run_id={run_id}, cases={case_ids}"))
    print("")

    passed = 0
    failed = 0
    for index, case_id in enumerate(case_ids, start=1):
        print(cyan_text(f"[{index}/{len(case_ids)}] Running case C{case_id}..."))
        time.sleep(args.delay)

        status_id = random.choice([STATUS_PASSED, STATUS_FAILED])
        status_name = STATUS_NAMES[status_id]
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        comment = f"Automated demo run at {timestamp}"

        if status_id == STATUS_PASSED:
            passed += 1
            print(green_text(f"  Result: {status_name}"))
        else:
            failed += 1
            print(red_text(f"  Result: {status_name}"))

        if args.dry_run:
            print(yellow_text(f"  (dry-run) would POST status_id={status_id} to case C{case_id}"))
        else:
            client.add_result_for_case(run_id, case_id, status_id, comment)
            print(f"  Posted to TestRail run {run_id}, case C{case_id}")

        print("")

    print(cyan_text(f"Done. Passed: {passed}, Failed: {failed}, Total: {len(case_ids)}"))


if __name__ == "__main__":
    main()
