# API Listener

`listen_with_playwright.py` launches a real Chromium window and captures every
request/response your browser sends to the target host (kubestg) while you
manually click through a flow (login, place a call, hang up). Each matching
call gets appended to `captured_traffic.jsonl` as one JSON object per line -
method, path, headers, request/response bodies. Static assets and known
browser noise (fonts, images, etc.) are filtered out.

Uses Playwright, which hooks into the browser's DevTools protocol directly -
no system/browser proxy to configure, no certificate-trust step, no separate
process to manage. (We tried a mitmproxy-based version first; it hit port
conflicts and PowerShell argument-quoting issues before it ever got to
capture anything, so this replaced it.)

## One-time setup

```powershell
..\..\.venv\Scripts\python.exe -m pip install -r requirements.txt
..\..\.venv\Scripts\python.exe -m playwright install chromium
```

## Run it

```powershell
$env:LISTEN_TARGET_HOST = "kubestg1.teamsolutions.am"   # set to the real kubestg host
..\..\.venv\Scripts\python.exe listen_with_playwright.py
```

A Chromium window opens straight to `https://kubestg1.teamsolutions.am`. Log
in, assign/activate an extension, place a call, hang up. Every matching call
streams into `captured_traffic.jsonl` and prints to the console. When done,
press Enter in the terminal - it closes the browser and stops.

Need a different starting page (e.g. straight to `/login`)?
```powershell
..\..\.venv\Scripts\python.exe listen_with_playwright.py --url "https://kubestg1.teamsolutions.am/login"
```

## After capturing

`captured_traffic.jsonl` is gitignored (it will contain real auth tokens and
phone numbers) - hand it back here in chat and I'll read it to pull out the
real endpoint paths, `companyShortName`, `flowCode`, and anything renamed
since the old environment, then update `../jmeter/login_extension_call_test.jmx`
to point at kubestg for real.
