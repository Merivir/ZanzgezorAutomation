# Playwright Load Test

Real-browser load test: N isolated browser contexts (one Chromium process,
each context = an isolated "incognito" session) each log in and drive the
actual UI, so any real WebRTC/SIP media negotiation the softphone widget does
happens for real - unlike the JMeter pipeline in `../jmeter/`, which only
replays plain HTTP calls and can't exercise in-browser WebRTC.

Login, the AVAILABLE/webrtc status check, and placing a real outbound call are
all confirmed working end-to-end against kubestg1 (verified with live runs -
including one real placed call, confirmed reaching the destination phone).
Selectors are ported from the existing Selenium page objects
(`tests/pages/login_page.py`, `tests/pages/softphone_page.py`) plus a couple
found by inspecting the live dashboard directly - that repo is read-only
reference here, nothing there was changed.

## Confirmed findings from live testing

- There is **no extension-selection step** on kubestg1 - test accounts are
  already `AVAILABLE` with their extension pre-assigned right after login
  (e.g. `1020 (webrtc)`). The old environment's dropdown-based
  `select_online_extension` flow doesn't apply here and isn't used.
- The `AVAILABLE`/`UNAVAILABLE` badge reflects real-time WebRTC/SIP
  registration status, not a manual toggle - it can briefly read
  `UNAVAILABLE` right after login (more likely under concurrent load) while
  registration finishes. `run_agent()` polls for up to ~20s.
- The outbound dialer's **flow code is `10306921`** on kubestg1 - different
  from the old environment's `10306927`.
- `data/6Client.csv` now holds real, confirmed-safe internal test/sink
  numbers (an internal "without balance" campaign list - can't be billed;
  one line is even labeled with the requester's own name as a personal test
  line). One of these was actually dialed for real during testing and
  reached the destination phone (which happened to be uncharged/off - dead
  battery - so it didn't answer; the call origination itself is confirmed
  working).
- kubestg1's `doLogout` has a server-side bug: it responds `302` (real
  success) but with a malformed `Location` header (wrong scheme/port).
  We treat the `302` itself as success and don't follow that redirect (same
  bug is visible in the JMeter pipeline's Logout thread group - not
  something to fix on our end).
- **Known bug, not yet root-caused:** in a real 10-agent run, `test_admin_1`
  and `test_admin_2` specifically (the first two users pulled from
  `101users.csv`) failed to reach `AVAILABLE`, while `test_admin_3..10` all
  succeeded. Both accounts work fine individually/in isolation (confirmed
  separately via the capture listener), so this looks tied to running them
  as the *first* concurrent pair rather than the accounts themselves being
  broken - possibly the SIP registrar being slower to process the first
  couple of near-simultaneous `REGISTER`s. Needs a dedicated repro (e.g. a
  run starting from `test_admin_3` instead, to see if the failure follows
  "first two in the batch" rather than "these two specific accounts") before
  trusting results from the first two agents in any run. Don't burn more
  test cycles on `test_admin_1`/`test_admin_2` specifically without a reason
  - use `test_admin_3` onward for one-off manual checks.

`--place-call` **places a real outgoing call** - still worth being deliberate
about scale (e.g. confirm before jumping straight to 10 concurrent real calls)
even though the destination numbers are confirmed safe.

## Run it

```powershell
$env:LOAD_TEST_BASE_URL = "https://kubestg1.teamsolutions.am"
..\..\.venv\Scripts\python.exe load_test.py --users 10 --no-place-call
```

That's login-only, 10 concurrent agents, headed (watch it happen) by default.
Flags:
- `--users N` - concurrent agents, pulled from `../data/101users.csv` in
  order (currently 10 real kubestg1 logins confirmed: `test_admin_1..10`).
- `--ramp-seconds N` - spread agent starts over N seconds (default 15).
- `--headless` - run without a visible window (for real scale runs).
- `--place-call` / `--no-place-call` (default **off**) - enables the `call`
  command below. Numbers come from `data/6Client.csv`, cycled across agents.

**Nothing dials automatically.** All agents log in first, then the run waits
on an interactive prompt:
```
> 
```
Type `call` and press Enter to place a call for **every** logged-in agent at
once - a real, simultaneous burst, triggered exactly when you want it (only
works if `--place-call` was passed; otherwise it just tells you so). Agents
that already dialed are skipped on a repeat `call`, so it's safe to run it
more than once if some agents weren't ready yet - the report distinguishes a
fresh dial (`OK (dialed just now)`) from a skipped repeat (`skipped (already
dialed earlier...)`), since both used to print an identical-looking `OK`.

After dialing, each agent waits up to 8s for a `BUSY` indicator - real
confirmation the call reached the PBX and was processed, not just that our
click didn't throw an exception (these are "without balance" sink numbers,
so `BUSY` rather than an answer is the expected, valid outcome). Reported per
agent as `BUSY confirmed` or `no BUSY seen in 8s - check manually`.

Type `hangup` to hang up every agent's active call at once (no-op for agents
not in a call). Type `end` and press Enter instead (or after) to log
everyone out for real (`GET /auth/doLogout?accessToken=...`, confirmed
working in `../jmeter/`) and close the browser.

Sessions stay open the whole time you're at the prompt - this is on purpose,
so you can actually watch the AVAILABLE/webrtc state and the call in the UI
instead of the script tearing everything down within seconds.

Note: kubestg1's `doLogout` has a server-side bug - it responds `302` (real
success) but with a malformed `Location` header (wrong scheme/port). We treat
the `302` itself as success and don't follow that redirect (same bug is
visible in the JMeter pipeline's Logout thread group - not something to fix
on our end).

Results (per-agent login/status/call/logout outcome and timing) are written
to `../results/playwright_run_<timestamp>.json`.
