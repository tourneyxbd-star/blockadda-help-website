# BlockAdda BD Help Website (CoalByte)

Bengali help page for the BlockAdda BD Minecraft Bedrock server
(`blockaddabd.mcsh.gg`, port `19132`) with a big **“সার্ভার চালু করুন”**
button. When a player presses it, this app logs in to the MCServerHost
panel over plain HTTP and tries to press Start, so players do not wait
for nova's 15-minute check.

- `GET /` — Bengali help page (address, port, live status, join steps)
- `GET /api/status` — server state via RakNet UDP ping (stdlib only)
- `POST /api/start` — panel login + Start attempt, rate-limited to
  **one attempt per 3 minutes** (global cooldown)
- `GET /healthz` — simple health check

## Deploy on CoalByte (1 GB RAM, Singapore, Python app hosting)

1. Create a new **App Hosting / Python** service on CoalByte
   (the existing free 1 GB Singapore slot).
2. Upload these files: `app.py`, `requirements.txt`, `Procfile`
   (do **not** upload `.venv/` if present locally).
3. Install command (if CoalByte asks):
   `pip install -r requirements.txt`
4. Start command:
   `gunicorn --workers 1 --threads 4 --timeout 120 --bind 0.0.0.0:$PORT app:app`
   (same as the `Procfile`). If CoalByte does not provide `$PORT`,
   set env var `PORT` to the port CoalByte assigns and use that number
   in the start command instead. Plain `python app.py` also works and
   reads `PORT` (default 8000).
5. Set the environment variables below in CoalByte's env/secret
   settings, then restart the service.
6. Open the CoalByte URL, check the page loads, then share that link
   in the BlockAdda BD Messenger group.

**Renewal:** CoalByte free hosting must be renewed every 5 days
(25 credits); missed renewal can delete the service after ~48 hours.
Keep a copy of these files outside CoalByte (they live in
`~/workspace/minecraft/blockadda-start-bot/`).

## Environment variables — Nakib must set these himself

| Variable | Required | Meaning |
|---|---|---|
| `MCSH_EMAIL` | **Yes** | MCServerHost account email/username |
| `MCSH_PASSWORD` | **Yes** | MCServerHost account password |
| `PORT` | If CoalByte assigns one | Port the app listens on (default 8000) |
| `MC_HOST` | No | Game server host (default `blockaddabd.mcsh.gg`) |
| `MC_PORT` | No | Game server port (default `19132`) |
| `MCSH_SERVER_URL` | No | Panel server page URL (default: BlockAdda BD server page) |
| `START_COOLDOWN_SECONDS` | No | Start rate limit (default `180`) |

⚠️ **Password safety:** type `MCSH_PASSWORD` only into CoalByte's
environment/secret settings yourself. Never put it in `app.py`, never
send it in chat, never commit it anywhere. The app reads it from the
environment only, never logs it, and never returns it to visitors.
Anyone with this password controls the MCServerHost account, so if
CoalByte ever looks compromised, change the MCServerHost password.

## How the start button works

1. Player presses “সার্ভার চালু করুন” → `POST /api/start`.
2. If an attempt happened in the last 3 minutes → HTTP 429 with wait time.
3. If the game server already answers a RakNet ping → “already online”.
4. Otherwise a background thread:
   - loads `https://www.mcserverhost.com/login`, finds the real login
     form (action URL + hidden/CSRF fields),
   - submits `MCSH_EMAIL` / `MCSH_PASSWORD` with a `requests` session,
   - opens the server panel page and looks for a start/power/wake
     endpoint in the page, also trying conventional paths
     (`<server-url>/start`, `/power`, `/wake`, `/resume`),
   - POSTs to the first endpoint that answers 200/201/202/204.
   - If there is no HTML login form (JS app), it falls back to common
     JSON login endpoints (`/api/auth/login`, `/api/login`, `/auth/login`).
5. The page polls `/api/status` every 15 s; status comes from a real
   RakNet unconnected ping to `blockaddabd.mcsh.gg:19132`
   (online/offline, player count, MOTD).

Even after a successful Start press, MCServerHost's free node can queue
the start when the machine is busy — the button removes nova's check
delay, not MCServerHost's queue.

## Verified vs untested (read this)

**Verified locally (2027-01-01):**
- Python syntax compiles; Flask app runs.
- `GET /` returns the Bengali page with the start button.
- `GET /api/status` returns JSON; RakNet ping code runs (server was
  asleep/offline during the test, so it correctly reported `offline`
  — a live `online` pong was **not** observed).
- `POST /api/start` without env vars returns the “not configured”
  path and the 3-minute cooldown returns HTTP 429 on a second press.
- No credentials are hardcoded anywhere in the code.

**Untested — cannot be tested without real credentials:**
- Whether MCServerHost's login accepts a plain HTTP form POST
  (it may require JavaScript, a captcha, or a different auth flow).
- The exact Start endpoint in the panel. The app *discovers*
  candidates from the server page and tries conventional paths, but
  none of these has been confirmed against the live panel.
- Whether MCServerHost blocks logins from CoalByte's Singapore IP
  (VPN/datacenter detection) or rate-limits repeated logins.
- End-to-end: button press → server actually online. This needs one
  real test after Nakib sets the env vars: press the button while the
  server is asleep and watch `/api/status` turn `online`. If it fails,
  the page shows which step failed (login / start endpoint not found /
  connection), and the fix is likely inspecting the panel's network
  requests in a browser and hardcoding the real endpoint in
  `panel_login_and_start()` — or falling back to a headless-browser
  (Selenium/Playwright) approach, which is heavier on 1 GB RAM.

**Not done:** not deployed anywhere; no real password used; MCServerHost
was not contacted with credentials during development.
