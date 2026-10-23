# Load Test

Everything related to load-testing the contact center lives **only** in this folder.
It is intentionally separate from the rest of `automation-api`, which is the existing
Selenium/pjsua functional-test automation (untouched by this work).

## Where this came from

This is not a from-scratch build. It's a recovered and reorganized version of a
working JMeter pipeline that was previously built against the **old** environment
(`kube1.teamsolutions.am`), found scattered across `Desktop\jmeter\` and the JMeter
install's `bin\` folder (JMeter saves test plans wherever you last "Save As", not
into a project folder — that's why it was hard to find).

## Folder layout

```
load test/
  jmeter/
    login_extension_call_test.jmx     the real pipeline: login -> pick extension -> make call -> hangup -> wrap-up
    reference_recorded_traffic.jmx    raw HTTP(S) Test Script Recorder capture (reference only, mostly disabled samplers)
  data/
    101users.csv        test_admin_1..101 / Test12345 (OLD env creds - see "What needs updating")
    6Extension.csv       extension numbers used for the "assign extension" step (OLD env values)
    6Client.csv           destination phone numbers dialed during the call step (OLD env values)
  scripts/
    run_test.bat          non-GUI JMeter run -> timestamped results + HTML dashboard report
    send_mail.ps1        zips the HTML report and emails it (reads creds from env vars, see below)
  runtime/                generated per-run state (gitignored) - user_runtime_info.csv
  results/                generated per-run JTL + HTML report (gitignored)
```

## The call flow this test drives

The app (an Angular/JS front end over a JSON REST API, `owner`/`accessToken` header
auth) exposes real endpoints behind the UI. The pipeline replays them directly,
chained across three JMeter Thread Groups via a shared CSV
(`runtime/user_runtime_info.csv`: `username,token,status,extension,callId`):

1. **Login** - `POST /auth/doLogin` (form-encoded `username`, `password`,
   `companyShortName`) -> auth token comes back in the `authkey` response header,
   captured with a regex extractor.
2. **Extension choose** - `POST /public/user-view/changeUserExtension`, then
   `POST /public/user-view/changeUserStatus` (Online, then Available),
   `GET /public/user-view/getNonExcludedStatuses`, `GET
   /public/user-view/getAllCompletedTasks`.
3. **Make Call** - `POST /public/user-view/makeCall` with
   `{"phoneNumber": "...", "flowCode": "..."}` -> response has a `callId`.
   After a hold, `POST /public/user-view/hangup-channel`, then the wrap-up calls:
   `GET /public/flow-code-management/getFlowCodesByTagName/outgoing`,
   `POST /public/resolution-management/getResolutionExternal`,
   `POST /public/resolution-management/getResolutionDictionaryByResolutionId`.

`reference_recorded_traffic.jmx` has a few more endpoints captured but never wired
into the pipeline (`getDailyCallCounts`, `getActiveChannelsCountFromAsterisk`,
`getAllExtensions`, mini-CRM `getDocTypes`, and two `streaming/channels-*` GETs) -
kept as reference in case reporting/dashboard load needs to be simulated too.

## What needs updating before this runs against the new environment

Nothing here has been pointed at the new environment yet - it still targets
`kube1.teamsolutions.am`, the old host. Before running:

1. **Base domain** - replace `kube1.teamsolutions.am` throughout
   `login_extension_call_test.jmx` with the new environment's host. (Tell me the
   new domain and I'll do this as a single scripted replace, same as the file-path
   port I already did.)
2. **`companyShortName`** in the login body - was empty on the old env (single-tenant
   login worked without it). Confirm whether the new env needs a value.
3. **`flowCode`** (`"10306927"` in `makeCall` and the wrap-up resolution calls) - this
   is an environment/client-specific outgoing-dialplan ID. It will not exist as-is on
   the new environment.
4. **Test users, extensions, and destination numbers** - `data/101users.csv`,
   `data/6Extension.csv`, `data/6Client.csv` all hold old-env values and need
   regenerating for the new one (see "Creating the users CSV" below).

The cleanest way to get #2/#3 (and confirm the flow hasn't changed) is exactly what
you originally asked for: log in and place one outgoing call by hand against the new
environment through **JMeter's own HTTP(S) Test Script Recorder** (Templates ->
Recording; it's a local proxy JMeter puts in front of your browser) - that's what
produced `reference_recorded_traffic.jmx` last time. Point your browser at the new
environment through that proxy, log in, assign an extension, place one call, hang up,
and JMeter will capture every request with real values for `companyShortName`,
`flowCode`, and any new/renamed endpoints. No separate proxy tool (mitmproxy etc.)
needed - reuse the same mechanism that already worked once.

## Creating the users CSV

`data/101users.csv` is just `username,password` (no header row, recycled across
threads). Once we know how many concurrent agents the new environment should be
tested with and whether test accounts already exist there or need provisioning,
I can generate a fresh CSV in this same format (and equivalent extension/number CSVs).

## Running

```
scripts\run_test.bat
```
Produces `results\run_<timestamp>\results.jtl` and an HTML dashboard under
`results\run_<timestamp>\html\`.

`scripts\send_mail.ps1` emails the zipped report - it now reads credentials from
environment variables (`JMETER_MAIL_FROM`, `JMETER_MAIL_TO`,
`JMETER_MAIL_APP_PASSWORD`) instead of the hardcoded Gmail app password that was in
the original script. **That app password was sitting in plaintext in a file on disk -
rotate/revoke it in the Google account if it's still active**, this file no longer
carries it.

## Why JMeter (not raw SIP / code-based)

The existing functional-automation repo places calls via a real SIP client
(`pjsua`) or a browser softphone widget. But this pipeline's discovery is that the
*web app itself* drives outgoing calls through a plain JSON REST API
(`makeCall` -> real `callId`, `hangup-channel` to end it) - the browser never speaks
SIP directly, it asks the backend to originate the call. That means hitting these
endpoints with JMeter *is* real load on the actual call-origination pipeline (Asterisk
channel counts, etc. are even exposed via `getActiveChannelsCountFromAsterisk` for
verification) - not a simulation of it. JMeter's thread groups, ramp-up, and CSV data
sets are a good fit for "N concurrent agents log in, go available, place a call" and
this pipeline already proves it out. Raw SIP tooling would only be needed if we
wanted to bypass the web app and stress the SIP trunk/PBX directly, which is a
different (and currently unneeded) question.
