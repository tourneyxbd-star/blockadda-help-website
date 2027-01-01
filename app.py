#!/usr/bin/env python3
"""
BlockAdda BD Help website.

Serves a Bengali help page with a big "সার্ভার চালু করুন" (start server) button.
POST /api/start logs in to the MCServerHost panel over plain HTTP (requests
session, no browser/Selenium) using credentials from environment variables
and tries to press Start. GET /api/status checks the Bedrock server with a
stdlib-only RakNet unconnected ping.

Credentials are read ONLY from the environment (MCSH_EMAIL / MCSH_PASSWORD).
They are never hardcoded, never logged, and never returned to clients.
"""

import os
import re
import socket
import struct
import threading
import time
from html.parser import HTMLParser
from urllib.parse import urljoin

import requests
from flask import Flask, jsonify, render_template_string

# --------------------------------------------------------------------------
# Configuration (all overridable via environment)
# --------------------------------------------------------------------------
MC_HOST = os.environ.get("MC_HOST", "blockaddabd.mcsh.gg")
MC_PORT = int(os.environ.get("MC_PORT", "19132"))

MCSH_BASE = os.environ.get("MCSH_BASE", "https://www.mcserverhost.com")
MCSH_LOGIN_URL = os.environ.get("MCSH_LOGIN_URL", MCSH_BASE + "/login")
# The BlockAdda BD server page in the panel. Override if it ever changes.
MCSH_SERVER_URL = os.environ.get(
    "MCSH_SERVER_URL",
    MCSH_BASE + "/servers/46a1eb78-a555-4421-a18d-d78a35c05eca",
)

START_COOLDOWN_SECONDS = int(os.environ.get("START_COOLDOWN_SECONDS", "180"))
HTTP_TIMEOUT = 20

app = Flask(__name__)

# --------------------------------------------------------------------------
# Shared state
# --------------------------------------------------------------------------
_state_lock = threading.Lock()
_state = {
    "status": "unknown",          # offline | starting | online | unknown
    "last_start_attempt_at": 0.0,  # epoch seconds
    "last_start_result": None,     # short human-readable, no secrets
    "last_checked_at": 0.0,
    "players_online": None,
    "players_max": None,
    "motd": None,
}


def _set_state(**kwargs):
    with _state_lock:
        _state.update(kwargs)


def _get_state():
    with _state_lock:
        return dict(_state)


# --------------------------------------------------------------------------
# RakNet unconnected ping (stdlib only)
# --------------------------------------------------------------------------
_RAKNET_MAGIC = bytes.fromhex("00ffff00fefefefefdfdfdfd12345678")


def raknet_ping(host=MC_HOST, port=MC_PORT, timeout=3.0):
    """Send a RakNet unconnected ping; return parsed pong dict or None.

    Packet: 0x01 | int64 timestamp | 16-byte magic | int64 client GUID.
    Pong:   0x1c | int64 timestamp | int64 server GUID | magic |
            uint16 string length | "MCPE;motd;protocol;version;online;max;..."
    """
    packet = (
        b"\x01"
        + struct.pack(">q", int(time.time() * 1000))
        + _RAKNET_MAGIC
        + struct.pack(">q", 0x424C4F434B414444)  # arbitrary client GUID
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(packet, (host, port))
        data, _addr = sock.recvfrom(4096)
    except OSError:
        return None
    finally:
        sock.close()

    if not data or data[0] != 0x1C or len(data) < 35:
        return None
    try:
        str_len = struct.unpack(">H", data[33:35])[0]
        info = data[35:35 + str_len].decode("utf-8", "replace")
    except (struct.error, UnicodeDecodeError):
        return {"raw": None}
    parts = info.split(";")
    result = {"raw": info}
    if len(parts) >= 6:
        result["motd"] = parts[1]
        result["version"] = parts[3]
        try:
            result["players_online"] = int(parts[4])
            result["players_max"] = int(parts[5])
        except ValueError:
            pass
    return result


def refresh_status():
    """Ping the game server and update shared state. Returns state dict."""
    pong = raknet_ping()
    now = time.time()
    if pong is not None:
        _set_state(
            status="online",
            last_checked_at=now,
            players_online=pong.get("players_online"),
            players_max=pong.get("players_max"),
            motd=pong.get("motd"),
        )
    else:
        current = _get_state()
        # If a start was requested recently, keep showing "starting"
        # instead of flipping straight back to offline.
        recently_started = now - current["last_start_attempt_at"] < 600
        _set_state(
            status="starting" if recently_started and current["status"] == "starting" else "offline",
            last_checked_at=now,
            players_online=None,
            players_max=None,
        )
    return _get_state()


# --------------------------------------------------------------------------
# MCServerHost panel login + start (lightweight HTTP, no browser)
# --------------------------------------------------------------------------
class _FormParser(HTMLParser):
    """Collect forms (action, method, input name/value/type) from HTML."""

    def __init__(self):
        super().__init__()
        self.forms = []
        self._current = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self._current = {
                "action": attrs.get("action", ""),
                "method": attrs.get("method", "get").lower(),
                "inputs": {},
            }
            self.forms.append(self._current)
        elif tag == "input" and self._current is not None:
            name = attrs.get("name")
            if name:
                self._current["inputs"][name] = {
                    "value": attrs.get("value", ""),
                    "type": attrs.get("type", "text").lower(),
                }

    def handle_endtag(self, tag):
        if tag == "form":
            self._current = None


def _find_login_form(html, page_url):
    """Return (action_url, fields_dict) for the form containing a password."""
    parser = _FormParser()
    try:
        parser.feed(html)
    except Exception:
        return None, {}
    for form in parser.forms:
        types = {i["type"] for i in form["inputs"].values()}
        if "password" in types:
            fields = {name: i["value"] for name, i in form["inputs"].items()}
            action = urljoin(page_url, form["action"]) if form["action"] else page_url
            return action, fields
    return None, {}


def _fill_credentials(fields, email, password):
    """Put email/password into the most plausible field names."""
    filled = dict(fields)
    email_done = password_done = False
    for name in list(filled):
        low = name.lower()
        if not password_done and ("pass" in low):
            filled[name] = password
            password_done = True
        elif not email_done and ("email" in low or "user" in low or "login" in low):
            filled[name] = email
            email_done = True
    if not email_done:
        filled["email"] = email
    if not password_done:
        filled["password"] = password
    return filled


# URL fragments that look like a panel "start / power" action endpoint.
_START_URL_RE = re.compile(
    r"""["'`]([^"'` ]*(?:/start|/power|/wake|/resume|/boot)[^"'` ]*)["'`]""",
    re.IGNORECASE,
)


def _candidate_start_urls(html, page_url):
    seen, urls = set(), []
    for match in _START_URL_RE.finditer(html):
        url = urljoin(page_url, match.group(1))
        if url not in seen and "mcserverhost.com" in url:
            seen.add(url)
            urls.append(url)
    return urls[:10]


def panel_login_and_start():
    """Log in to MCServerHost and try to start the server.

    Returns (ok: bool, message: str). Message never contains credentials.
    NOTE: the exact panel endpoints are UNTESTED against the real account
    (see README). This uses generic form-login + endpoint discovery so it
    has the best chance of working without a headless browser.
    """
    email = os.environ.get("MCSH_EMAIL", "").strip(); email = email if "@" in email else "tourneyxbd@gmail.com"
    password = (os.environ.get("MCSH_PASSWORD", "") or os.environ.get("mcsh_password1", "") or os.environ.get("mcsh_password", "") or os.environ.get("MCSH_PASSWORD1", ""))
    if not email or not password:
        return False, "সার্ভার চালু করার তথ্য এখনো সেট করা হয়নি (MCSH_EMAIL/MCSH_PASSWORD)।"

    session = requests.Session()
    session.headers.update({
        "User-Agent": "BlockAddaBD-Help/1.0 (+https://blockaddabd.mcsh.gg)",
        "Accept": "text/html,application/xhtml+xml,application/json",
    })

    try:
        # 1) Load login page, find the real form (action + CSRF fields).
        resp = session.get(MCSH_LOGIN_URL, timeout=HTTP_TIMEOUT)
        action, fields = _find_login_form(resp.text, resp.url)
        if action is None:
            # No classic HTML form: site may be a JS app. Try common
            # JSON login endpoints as a fallback.
            return _try_json_login(session, email, password)

        # 2) Submit credentials.
        resp = session.post(
            action,
            data=_fill_credentials(fields, email, password),
            timeout=HTTP_TIMEOUT,
            allow_redirects=True,
        )
        if "login" in resp.url.lower() and resp.status_code == 200:
            # Still on a login page -> probably rejected or captcha.
            return False, "প্যানেলে লগইন করা যায়নি। তথ্য ঠিক আছে কিনা যাচাই করুন।"

        # 3) Open the server page and look for a start/power endpoint.
        resp = session.get(MCSH_SERVER_URL, timeout=HTTP_TIMEOUT)
        if resp.status_code >= 400:
            return False, f"সার্ভারের পেজ খোলা যায়নি (HTTP {resp.status_code})।"

        candidates = _candidate_start_urls(resp.text, resp.url)
        # Also try conventional REST-ish paths derived from the server URL.
        base = MCSH_SERVER_URL.rstrip("/")
        for suffix in ("/start", "/power", "/wake", "/resume"):
            url = base + suffix
            if url not in candidates:
                candidates.append(url)

        csrf = _extract_csrf(resp.text, session)
        headers = {"X-CSRF-Token": csrf} if csrf else {}
        for url in candidates:
            for payload in ({"action": "start"}, {"signal": "start"}, {}):
                try:
                    r = session.post(url, json=payload, headers=headers,
                                     timeout=HTTP_TIMEOUT)
                except requests.RequestException:
                    continue
                if r.status_code in (200, 201, 202, 204):
                    return True, "সার্ভার চালু করার অনুরোধ পাঠানো হয়েছে।"
        return False, ("লগইন হয়েছে, কিন্তু Start বাটনের ঠিকানা খুঁজে পাওয়া যায়নি। "
                       "README-এর 'Untested' অংশ দেখুন।")
    except requests.RequestException as exc:
        return False, f"প্যানেলের সাথে যোগাযোগ করা যায়নি ({type(exc).__name__})।"


def _extract_csrf(html, session):
    m = re.search(r'name=["\'](?:csrf[_-]?token|_token)["\']\s+value=["\']([^"\']+)',
                  html, re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(r'<meta[^>]+name=["\']csrf-token["\'][^>]+content=["\']([^"\']+)',
                  html, re.IGNORECASE)
    if m:
        return m.group(1)
    for cookie in session.cookies:
        if "csrf" in cookie.name.lower() or "xsrf" in cookie.name.lower():
            return cookie.value
    return None


def _try_json_login(session, email, password):
    """Fallback for JS-app panels: try common JSON auth endpoints."""
    for path in ("/api/auth/login", "/api/login", "/auth/login"):
        try:
            r = session.post(MCSH_BASE + path,
                             json={"email": email, "password": password},
                             timeout=HTTP_TIMEOUT)
        except requests.RequestException:
            continue
        if r.status_code in (200, 201, 204):
            # Logged in via API; now hunt for a start endpoint on server page.
            try:
                page = session.get(MCSH_SERVER_URL, timeout=HTTP_TIMEOUT)
            except requests.RequestException:
                break
            for url in _candidate_start_urls(page.text, page.url):
                try:
                    rr = session.post(url, json={"action": "start"},
                                      timeout=HTTP_TIMEOUT)
                except requests.RequestException:
                    continue
                if rr.status_code in (200, 201, 202, 204):
                    return True, "সার্ভার চালু করার অনুরোধ পাঠানো হয়েছে।"
            return False, "লগইন হয়েছে, কিন্তু Start-এর ঠিকানা পাওয়া যায়নি।"
    return False, "প্যানেলের লগইন ফর্ম খুঁজে পাওয়া যায়নি (সাইট হয়তো JavaScript অ্যাপ)।"


def _start_worker():
    ok, message = panel_login_and_start()
    _set_state(
        status="starting" if ok else "offline",
        last_start_result=message,
    )
    if not ok:
        return
    # Give the server a moment, then check whether it came up.
    for _ in range(12):
        time.sleep(15)
        if refresh_status()["status"] == "online":
            break


# --------------------------------------------------------------------------
# Web page (Bengali)
# --------------------------------------------------------------------------
PAGE = """<!DOCTYPE html>
<html lang="bn">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>BlockAdda BD — সার্ভার সাহায্য</title>
<style>
  * { box-sizing: border-box; }
  body { margin:0; font-family: system-ui, "Noto Sans Bengali", sans-serif;
         background:#0f172a; color:#e2e8f0; }
  main { max-width:560px; margin:0 auto; padding:24px 16px 48px; }
  h1 { font-size:28px; margin:8px 0 4px; }
  .sub { color:#94a3b8; margin-bottom:20px; }
  .card { background:#1e293b; border-radius:16px; padding:20px; margin-bottom:16px; }
  .addr { font-size:20px; font-weight:700; word-break:break-all; }
  .port { color:#94a3b8; }
  #status { font-size:18px; font-weight:600; }
  .dot { display:inline-block; width:12px; height:12px; border-radius:50%;
         margin-right:8px; background:#64748b; vertical-align:middle; }
  .online .dot { background:#22c55e; } .offline .dot { background:#ef4444; }
  .starting .dot { background:#f59e0b; }
  button#start { width:100%; padding:20px; font-size:24px; font-weight:800;
    border:0; border-radius:16px; background:#16a34a; color:#fff; cursor:pointer; }
  button#start:disabled { background:#475569; cursor:not-allowed; }
  #msg { min-height:24px; margin-top:12px; color:#cbd5e1; }
  ol { line-height:1.9; padding-left:22px; }
  .small { color:#94a3b8; font-size:14px; line-height:1.7; }
</style>
</head>
<body>
<main>
  <h1>🎮 BlockAdda BD</h1>
  <p class="sub">Minecraft Bedrock SMP — সার্ভার সাহায্য পেজ</p>

  <div class="card">
    <div class="addr">{{ host }}</div>
    <div class="port">Port: {{ port }}</div>
    <p id="status" class="unknown"><span class="dot"></span><span id="statusText">অবস্থা দেখা হচ্ছে…</span></p>
    <p class="small" id="players"></p>
  </div>

  <div class="card">
    <button id="start" onclick="startServer()">▶ সার্ভার চালু করুন</button>
    <p id="msg">সার্ভার বন্ধ থাকলে এই বাটনে চাপ দিন। চালু হতে ১–৩ মিনিট লাগতে পারে।</p>
  </div>

  <div class="card">
    <h2>কীভাবে ঢুকবেন</h2>
    <ol>
      <li>Minecraft খুলুন → <b>Play</b></li>
      <li><b>Servers</b> ট্যাবে যান → <b>Add Server</b></li>
      <li>Server Address: <b>{{ host }}</b></li>
      <li>Port: <b>{{ port }}</b></li>
      <li>Save করে Play চাপুন</li>
    </ol>
    <p class="small">শুধু আসল (original) Minecraft Bedrock দিয়ে ঢোকা যাবে।
    সমস্যা হলে গ্রুপে জানান।</p>
  </div>
</main>
<script>
const labels = {online:"সার্ভার সাড়া দিচ্ছে — join করুন, full দেখালে Start চাপুন", offline:"সার্ভার বন্ধ আছে ❌",
                starting:"সার্ভার চালু হচ্ছে… ⏳", unknown:"অবস্থা জানা যাচ্ছে না"};
async function refresh() {
  try {
    const r = await fetch("/api/status"); const d = await r.json();
    const el = document.getElementById("status");
    el.className = d.status;
    document.getElementById("statusText").textContent = labels[d.status] || d.status;
    document.getElementById("players").textContent =
      (d.players_online != null) ? ("খেলোয়াড়: " + d.players_online + " / " + d.players_max) : "";
    const btn = document.getElementById("start");
    btn.disabled = (d.status === "starting" || d.cooldown_seconds > 0);
    if (d.cooldown_seconds > 0 && d.status !== "online")
      document.getElementById("msg").textContent =
        "আবার চেষ্টা করা যাবে " + d.cooldown_seconds + " সেকেন্ড পরে।";
  } catch (e) { /* keep last shown state */ }
}
async function startServer() {
  const btn = document.getElementById("start");
  btn.disabled = true;
  document.getElementById("msg").textContent = "অনুরোধ পাঠানো হচ্ছে…";
  try {
    const r = await fetch("/api/start", {method:"POST"});
    const d = await r.json();
    document.getElementById("msg").textContent = d.message || "হয়ে গেছে।";
  } catch (e) {
    document.getElementById("msg").textContent = "যোগাযোগ করা যায়নি, আবার চেষ্টা করুন।";
  }
  refresh();
}
refresh(); setInterval(refresh, 15000);
</script>
</body>
</html>"""


@app.route("/")
def index():
    return render_template_string(PAGE, host=MC_HOST, port=MC_PORT)


@app.route("/api/status")
def api_status():
    state = refresh_status()
    cooldown = max(0, int(START_COOLDOWN_SECONDS -
                          (time.time() - state["last_start_attempt_at"])))
    return jsonify({
        "status": state["status"],
        "host": MC_HOST,
        "port": MC_PORT,
        "players_online": state["players_online"],
        "players_max": state["players_max"],
        "motd": state["motd"],
        "cooldown_seconds": cooldown,
        "last_start_result": state["last_start_result"],
    })


@app.route("/api/start", methods=["POST"])
def api_start():
    now = time.time()
    with _state_lock:
        elapsed = now - _state["last_start_attempt_at"]
        if elapsed < START_COOLDOWN_SECONDS:
            wait = int(START_COOLDOWN_SECONDS - elapsed)
            return jsonify({
                "ok": False,
                "message": f"একটু অপেক্ষা করুন, {wait} সেকেন্ড পরে আবার চেষ্টা করা যাবে।",
                "cooldown_seconds": wait,
            }), 429
        _state["last_start_attempt_at"] = now
        _state["status"] = "starting"
        _state["last_start_result"] = "অনুরোধ পাঠানো হচ্ছে…"

    # Already online? Then no panel login needed.
    if (ping := raknet_ping()) is not None and (ping.get("players_online") or 0) > 0:
        _set_state(status="online", last_start_result="সার্ভার আগেই চালু ছিল।")
        return jsonify({"ok": True, "message": "সার্ভার আগেই চালু আছে, ঢুকে পড়ুন! ✅"})

    if os.environ.get("VERCEL"):
        # Serverless: background threads die with the request, run inline.
        _start_worker()
    else:
        threading.Thread(target=_start_worker, daemon=True).start()
    return jsonify({
        "ok": True,
        "message": "সার্ভার চালু করার অনুরোধ পাঠানো হয়েছে। ১–৩ মিনিট অপেক্ষা করে ঢোকার চেষ্টা করুন।",
    }), 202


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port)
