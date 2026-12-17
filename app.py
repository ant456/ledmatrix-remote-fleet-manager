"""LEDMatrix Remote Fleet Manager (M5, first pass).

A small local control page for the gift devices: online status (via the
relay's /status/<id>), remote brightness and firmware-update actions (via
the relay's "ctl" role -- same protocol relay-worker/push_ota.py and
set_brightness.py use from the command line), and a link out to each
device's own LEDMatrix instance for full plugin/content configuration
(deliberately not reimplemented here -- see the project plan).

Run: python app.py  (serves http://localhost:5050)
First time: python app.py set-password   (the page is locked until a password exists)

This page is meant to be reachable from the internet (Cloudflare Tunnel), so every route
except /login needs the admin password. See "Login" below.
"""
import asyncio
import functools
import getpass
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

import requests
import websockets
from flask import Flask, abort, redirect, render_template_string, request, session, url_for
from werkzeug.security import generate_password_hash

import instances

# static_folder=None: there is no static folder, and a /static route would be one more endpoint to reason about.
app = Flask(__name__, static_folder=None)
log = logging.getLogger("fleet-manager")
HERE = Path(__file__).resolve().parent
#: Run via a scheduled task under pythonw.exe (no console), so without an explicit handler every log.info/
#: log.exception call above went nowhere -- this is what let the reconcile-loop bug below run silently for days.
_log_handler = logging.FileHandler(HERE / "fleet-manager.log", encoding="utf-8")
_log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(_log_handler)
log.setLevel(logging.INFO)
DEVICES_PATH = HERE / "devices.json"
RELAY_HOST = os.environ.get("RELAY_HOST", "ledmatrix-relay.narberthfire.workers.dev")


# -- Login ----------------------------------------------------------------------------------------------------
#
# One shared admin password (a one-user household tool, not an account system).
#   FLEET_ADMIN_PASSWORD env var, else fleet-manager/admin_password.txt (gitignored). `python app.py set-password`
#   writes the file. Read once at startup: restart to change it. Without a password, nothing can log in.
# Sessions are signed cookies. The signing key is persisted in fleet-manager/session_secret.txt (gitignored; or
#   FLEET_SESSION_SECRET) so logins survive a restart, and is mixed with the password, so changing the password
#   signs everyone out.
# Cookie: SameSite=Lax, HttpOnly, host-only by default. Set FLEET_COOKIE_DOMAIN=.example.com when Fleet Manager and
#   the per-device pages are subdomains of one domain: they then share one cookie (same name, same key, which
#   instances.py hands to every instance) and one login covers all of them. FLEET_COOKIE_SECURE=1 once you are on
#   https (Cloudflare Tunnel), so the cookie is never sent in the clear.

MIN_PASSWORD_LEN = 8
ADMIN_PASSWORD_PATH = HERE / "admin_password.txt"
SESSION_SECRET_PATH = HERE / "session_secret.txt"
LOGIN_ATTEMPTS = 5          # wrong passwords allowed per client...
LOGIN_WINDOW_S = 60         # ...per this many seconds
SESSION_DAYS = 30


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _load_admin_password() -> str:
    """The admin password, or "" when none is configured (or it is too short to be one)."""
    pw = os.environ.get("FLEET_ADMIN_PASSWORD", "")
    if not pw:
        try:
            pw = ADMIN_PASSWORD_PATH.read_text(encoding="utf-8").rstrip("\r\n")
        except OSError:
            pw = ""
    if pw and len(pw) < MIN_PASSWORD_LEN:
        log.error("The admin password is shorter than %d characters, so it is ignored; logins are disabled.",
                  MIN_PASSWORD_LEN)
        return ""
    return pw


def _load_session_secret() -> str:
    """The persistent base for signing session cookies; created on first start."""
    env = os.environ.get("FLEET_SESSION_SECRET", "").strip()
    if env:
        return env
    try:
        value = SESSION_SECRET_PATH.read_text(encoding="utf-8").strip()
        if value:
            return value
    except OSError:
        pass
    value = secrets.token_hex(32)
    SESSION_SECRET_PATH.write_text(value + "\n", encoding="utf-8")
    return value


ADMIN_PASSWORD = _load_admin_password()
_SESSION_SECRET = _load_session_secret()
COOKIE_DOMAIN = os.environ.get("FLEET_COOKIE_DOMAIN", "").strip()


def _derive(purpose: str) -> str:
    """A signing key for one purpose, bound to the persistent secret AND the current password."""
    return hmac.new(_SESSION_SECRET.encode("utf-8"), f"{purpose}|{ADMIN_PASSWORD}".encode("utf-8"),
                    hashlib.sha256).hexdigest()


app.secret_key = _derive("shared" if COOKIE_DOMAIN else "fleet")
app.config.update(
    SESSION_COOKIE_NAME="ledmatrix_session" if COOKIE_DOMAIN else "fleet_session",
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=_truthy("FLEET_COOKIE_SECURE"),
    PERMANENT_SESSION_LIFETIME=SESSION_DAYS * 24 * 3600,
)
if COOKIE_DOMAIN:
    app.config["SESSION_COOKIE_DOMAIN"] = COOKIE_DOMAIN

# What every LEDMatrix instance this Fleet Manager starts is told (see instances.env_for). Always guest mode, so
# an instance is fail-closed even with no password yet: visitors get only the customer pages. The password is
# passed as a salted hash, never in the clear; the cookie key is the shared one, so (with FLEET_COOKIE_DOMAIN)
# a login here is a login there.
instances.EXTRA_ENV.update({
    "LEDMATRIX_GUEST_MODE": "1",
    # Per the owner's choice recipients may install/uninstall anything ("all"). "store" limits them to the curated
    # Plugin Store (no GitHub URL, custom repos or .star upload); "none" makes plugin changes admin-only.
    "LEDMATRIX_GUEST_INSTALLS": os.environ.get("FLEET_GUEST_INSTALLS", "all"),
})
if ADMIN_PASSWORD:
    instances.EXTRA_ENV.update({
        "LEDMATRIX_ADMIN_PASSWORD_HASH": generate_password_hash(ADMIN_PASSWORD),
        "LEDMATRIX_SESSION_SECRET": _derive("shared"),
    })
if COOKIE_DOMAIN:
    instances.EXTRA_ENV["LEDMATRIX_COOKIE_DOMAIN"] = COOKIE_DOMAIN
if _truthy("FLEET_COOKIE_SECURE"):
    instances.EXTRA_ENV["LEDMATRIX_COOKIE_SECURE"] = "1"

_LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
_failures: dict = {}
_failures_lock = threading.Lock()


def _client_ip() -> str:
    """The visitor's address. Behind the tunnel every request comes from 127.0.0.1 (cloudflared on this PC), so a
    Cloudflare header is believed only on a loopback connection: anyone else could send it themselves."""
    ip = request.remote_addr or ""
    if ip in _LOOPBACK:
        forwarded = request.headers.get("CF-Connecting-IP", "").strip()
        if forwarded:
            return forwarded
    return ip


def _rate_limited() -> bool:
    now = time.monotonic()
    with _failures_lock:
        recent = [t for t in _failures.get(_client_ip(), []) if now - t < LOGIN_WINDOW_S]
        _failures[_client_ip()] = recent
        return len(recent) >= LOGIN_ATTEMPTS


def _note_failure() -> None:
    with _failures_lock:
        _failures.setdefault(_client_ip(), []).append(time.monotonic())


def _safe_next(target) -> str:
    """``target`` if it is a path on this server to return to after login, else "/"."""
    if not isinstance(target, str) or not target.startswith("/") or target.startswith("//"):
        return "/"
    for candidate in (target, unquote(target)):
        if candidate.startswith("//") or "\\" in candidate or any(ord(c) < 32 or ord(c) == 127 for c in candidate):
            return "/"
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or parts.path.rstrip("/") in ("/login", "/logout"):
        return "/"
    return target


# The flag web_interface/auth.py (the LEDMatrix instances) puts in its session cookie. With FLEET_COOKIE_DOMAIN the
# cookie is shared and signed with one key, so a login on an instance's page counts here too, and this login
# counts there: we set and accept both flags.
INSTANCE_SESSION_FLAG = "ledmatrix_auth"


def _logged_in() -> bool:
    if not ADMIN_PASSWORD:
        return False
    if session.get("admin") is True:
        return True
    return bool(COOKIE_DOMAIN) and session.get(INSTANCE_SESSION_FLAG) is True


def require_admin(view):
    """Redirect to the login form unless this browser has logged in. Wraps every route but /login and /logout."""
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        if not _logged_in():
            back = request.full_path.rstrip("?") if request.method == "GET" else "/"
            return redirect(url_for("login", next=_safe_next(back)))
        return view(*args, **kwargs)
    return wrapper


def _load_admin_secret() -> str:
    """Admin secret for the relay's /admin/devices (auto-discovery) endpoint.

    Resolution order: FLEET_ADMIN_SECRET env var, then a local
    fleet-manager/admin_secret.txt, then ../relay-worker/admin_secret.txt.
    All are gitignored. Discovery is simply disabled if none is found.
    """
    env = os.environ.get("FLEET_ADMIN_SECRET", "")
    if env:
        return env.strip()
    here = Path(__file__).resolve().parent
    for candidate in (here / "admin_secret.txt", here.parent / "relay-worker" / "admin_secret.txt"):
        try:
            val = candidate.read_text().strip()
            if val:
                return val
        except OSError:
            continue
    return ""


ADMIN_SECRET = _load_admin_secret()


def load_devices() -> list:
    return json.loads(DEVICES_PATH.read_text())["devices"]


def save_devices(devices: list) -> None:
    # Keep any other top-level settings in the file (public_url_template): only "devices" is ours to rewrite.
    try:
        extras = {k: v for k, v in json.loads(DEVICES_PATH.read_text()).items() if k != "devices"}
    except (OSError, ValueError, AttributeError):
        extras = {}
    # Write-then-rename, so a crash mid-write can never leave a truncated devices.json (it holds every token).
    tmp = DEVICES_PATH.with_name(DEVICES_PATH.name + ".tmp")
    tmp.write_text(json.dumps({**extras, "devices": devices}, indent=2) + "\n")
    os.replace(tmp, DEVICES_PATH)


# -- The link to hand to a gift recipient ----------------------------------------------------------------------

def _public_url_template() -> str:
    """FLEET_PUBLIC_URL_TEMPLATE, else "public_url_template" in devices.json. "" when neither is set.

    e.g. "https://{device_id}.example.com/". Placeholders: {device_id}, {short_id} (its first 8 characters),
    {name} (the device name as a lowercase hostname-safe slug) and {port} (that device's instance port).
    """
    template = os.environ.get("FLEET_PUBLIC_URL_TEMPLATE", "").strip()
    if template:
        return template
    try:
        return str(json.loads(DEVICES_PATH.read_text()).get("public_url_template") or "").strip()
    except (OSError, ValueError, AttributeError):
        return ""


def _name_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


def _instance_port(device: dict):
    meta = instances._read_meta(device["device_id"]) or {}
    if meta.get("port"):
        return meta["port"]
    match = re.search(r":(\d+)/?$", device.get("web_ui_url") or "")
    return int(match.group(1)) if match else ""


def public_url(device: dict, template: str = None) -> str:
    """The URL to give this device's recipient, or "" when there is none or it is not a web address.

    A device's own "public_url" in devices.json wins over the template: use it for a hostname that cannot be derived
    from the device (a subdomain you chose by hand). It is held to the same rule: plain http(s) only.
    """
    explicit = str(device.get("public_url") or "").strip()
    if explicit:
        return explicit if re.match(r"^https?://[^\s]+$", explicit) else ""
    template = _public_url_template() if template is None else template
    if not template:
        return ""
    device_id = device["device_id"]
    values = {"device_id": device_id, "short_id": device_id[:8],
              "name": _name_slug(device.get("name", "")) or device_id[:8], "port": _instance_port(device)}
    try:
        url = template.format_map(values)
    except (KeyError, IndexError, ValueError, AttributeError):
        return ""
    # Only ever http(s): this ends up in an href, and a template typo must not become a javascript: link.
    return url if re.match(r"^https?://[^\s]+$", url) else ""


# -- Giving a new device a public Cloudflare Tunnel URL automatically -----------------------------------------

#: Same tunnel/domain/service already set up by hand for the first two devices (see ~/.cloudflared/config.yml):
#: one cloudflared Windows service, one tunnel, one hostname per device under this domain. Override via env if the
#: tunnel is ever recreated under a different name, or a second domain is added.
TUNNEL_NAME = os.environ.get("FLEET_TUNNEL_NAME", "ledmatrix-remote")
TUNNEL_DOMAIN = os.environ.get("FLEET_TUNNEL_DOMAIN", "brighter.stream")
TUNNEL_CONFIG_PATH = Path(os.environ.get("FLEET_CLOUDFLARED_CONFIG") or (Path.home() / ".cloudflared" / "config.yml"))
CLOUDFLARED_EXE = os.environ.get("FLEET_CLOUDFLARED_EXE", r"C:\Program Files (x86)\cloudflared\cloudflared.exe")
CLOUDFLARED_SERVICE = os.environ.get("FLEET_CLOUDFLARED_SERVICE", "Cloudflared")


#: Hidden-window flag for subprocess.run() below. Fleet Manager runs under pythonw.exe (no console of its own),
#: so without this every call here used to flash a brand-new, briefly-visible console window on screen.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

#: device_id -> last time a Cloudflared restart was attempted for it, so a restart that keeps failing (e.g. the
#: scheduled task lacking the privilege to restart a Windows service) retries at a slow backoff instead of either
#: hammering the service every reconcile tick forever (each restart briefly drops every other device's tunnel
#: too) or giving up silently after one try.
_RESTART_BACKOFF_S = 60 * 60
_last_restart_attempt: dict = {}


def _hostname_for_device(device_id: str) -> str:
    """A stable (not random) subdomain derived from the device's own ID, so retrying after a failure reuses the
    exact same hostname instead of picking a fresh random one and orphaning the old DNS record/ingress line.
    """
    return hashlib.sha1(device_id.encode()).hexdigest()[:6] + "." + TUNNEL_DOMAIN


def _add_tunnel_ingress(hostname: str, port: int) -> bool:
    """Insert a new ingress rule just above the catch-all (`service: http_status:...`), or at the end if there
    isn't one. Plain text, not a YAML library: the file is small and hand-written, written by this same function
    from here on, and stays in the exact 2-space/4-space style the existing rules already use.

    Idempotent: a hostname already present is left untouched (not duplicated). Returns whether the file actually
    changed, so the caller only restarts the service when there's something new for it to pick up.
    """
    lines = TUNNEL_CONFIG_PATH.read_text(encoding="utf-8").splitlines(keepends=True)
    if any(re.match(r"\s*-\s*hostname:\s*" + re.escape(hostname) + r"\s*$", line) for line in lines):
        return False
    entry = f"  - hostname: {hostname}\n    service: http://localhost:{port}\n"
    for i, line in enumerate(lines):
        if re.match(r"\s*-\s*service:\s*http_status:", line):
            lines.insert(i, entry)
            break
    else:
        lines.append(entry)
    TUNNEL_CONFIG_PATH.write_text("".join(lines), encoding="utf-8")
    return True


def ensure_public_url(device: dict) -> dict:
    """Give `device` a public Cloudflare Tunnel URL the first time it has a running instance and doesn't have one
    yet: routes a hostname derived from its device ID to the tunnel, adds the matching ingress rule to
    cloudflared's config.yml, and restarts the Cloudflared service to pick it up. Returns devices.json fields to
    update (just "public_url"), same shape as instances.ensure().

    Never overwrites an explicit public_url already on the device (see public_url()'s docstring -- that field is
    also how you'd hand-pick a nicer hostname instead of the derived one).
    """
    if device.get("public_url") or not TUNNEL_DOMAIN:
        return {}
    port = _instance_port(device)
    if not port:
        return {}  # instance isn't provisioned/running yet; this just tries again on the next reconcile
    device_id = device["device_id"]
    hostname = _hostname_for_device(device_id)
    subprocess.run([CLOUDFLARED_EXE, "tunnel", "route", "dns", TUNNEL_NAME, hostname],
                   check=True, capture_output=True, text=True, timeout=30, creationflags=_NO_WINDOW)
    ingress_changed = _add_tunnel_ingress(hostname, port)
    last_attempt = _last_restart_attempt.get(device_id, 0)
    if not ingress_changed and (time.time() - last_attempt) < _RESTART_BACKOFF_S:
        return {}  # already tried restarting the service for this device recently; wait out the backoff
    _last_restart_attempt[device_id] = time.time()
    subprocess.run(["powershell", "-NoProfile", "-Command", f"Restart-Service -Name {CLOUDFLARED_SERVICE} -Force"],
                   check=True, capture_output=True, text=True, timeout=30, creationflags=_NO_WINDOW)
    log.info("gave %s a public URL: https://%s/", device_id, hostname)
    return {"public_url": f"https://{hostname}/"}


#: device_id -> the public_url last successfully pushed into that instance's remote-link plugin config, so a
#: reconcile pass that finds nothing new doesn't re-POST (and re-save config.json) every 60 seconds forever.
_pushed_remote_link_url = {}


def _sync_remote_link_config(device: dict) -> None:
    """Push the device's current public_url into its own instance's "remote-link" plugin (plugin-repos/
    remote-link/ -- shows it as a QR code + short text), via that instance's own local web API, exactly the
    way the plugin's own settings page would save it. Never touches devices.json or any other instance; each
    instance only ever learns its own URL.
    """
    url = device.get("public_url") or ""
    if not url or _pushed_remote_link_url.get(device["device_id"]) == url:
        return
    port = _instance_port(device)
    if not port:
        return
    try:
        r = requests.post(
            f"http://127.0.0.1:{port}/api/v3/plugins/config",
            json={"plugin_id": "remote-link", "config": {"public_url": url}},
            timeout=10,
        )
        r.raise_for_status()
    except requests.RequestException:
        log.exception("could not push public_url to remote-link for %s", device["device_id"])
        return
    _pushed_remote_link_url[device["device_id"]] = url


REMOVED_PATH = Path(__file__).resolve().parent / "removed_devices.json"


def load_removed() -> dict:
    """Devices the user removed: {device_id: {"name": ..., "removed_at": ...}}.

    The relay keeps listing a device until someone deletes it there, and reconcile() adds back everything the relay
    lists, so a device only stays removed if the Fleet Manager remembers that it was. No tokens are kept here.
    """
    try:
        data = json.loads(REMOVED_PATH.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_removed(removed: dict) -> None:
    tmp = REMOVED_PATH.with_name(REMOVED_PATH.name + ".tmp")
    tmp.write_text(json.dumps(removed, indent=2) + "\n")
    os.replace(tmp, REMOVED_PATH)


def discover_devices() -> list:
    """Fetch registered devices from the relay and return new ones not yet in devices.json."""
    if not ADMIN_SECRET:
        return []
    try:
        r = requests.get(
            f"https://{RELAY_HOST}/admin/devices",
            headers={"Authorization": f"Bearer {ADMIN_SECRET}"},
            timeout=10,
        )
        r.raise_for_status()
        registered = r.json()
    except requests.RequestException:
        return []

    current = load_devices()
    existing_ids = {d["device_id"] for d in current}
    removed_ids = set(load_removed())
    new_devices = []
    for device_id, token in registered.items():
        # The relay's registration endpoint is public, so an id is untrusted input: it becomes a folder name in
        # instances.py. Anything that is not a plain token is ignored rather than provisioned.
        if not instances.valid_device_id(device_id) or not isinstance(token, str):
            continue
        if device_id not in existing_ids and device_id not in removed_ids:
            new_devices.append({
                "name": f"Device {device_id[:8]}",
                "device_id": device_id,
                "token": token,
                "relay_host": RELAY_HOST,
                "lan_host": "",
                "web_ui_url": "",
            })
    return new_devices


def _lan_ip(device: dict) -> str:
    """The device's own LAN address, as it reports it over the relay (works wherever the device is)."""
    if not relay_status(device).get("device_connected"):
        return ""
    try:
        reply = asyncio.run(_ctl_send(device, {"type": "get_status"}, timeout=5.0))
    except Exception:
        return ""
    ip = str(reply.get("ip") or "")
    return ip if ip and ip != "0.0.0.0" else ""


# Page loads and the background loop both reconcile; only one at a time.
_reconcile_lock = threading.Lock()
RECONCILE_INTERVAL_S = 60


def reconcile() -> int:
    """Bring everything in line with what is registered on the relay. Returns how many devices were just added.

    1. Devices registered on the relay that aren't in devices.json yet are added.
    2. Every device (but the hand-run primary one) gets its own LEDMatrix instance -- instances/<device_id>/ in the
       shared checkout -- provisioned if it doesn't exist and started if it isn't running (see instances.py).
    3. Every device without one yet gets a public Cloudflare Tunnel URL (see ensure_public_url()), and that URL is
       kept pushed into its own instance's "remote-link" plugin config (see _sync_remote_link_config()), which
       shows it as a QR code on the panel.
    4. devices.json gets that instance's web UI link, and the device's LAN address once it is known.
    Idempotent and cheap when there is nothing to do, so it runs on every page load and every minute.
    """
    with _reconcile_lock:
        new_devices = discover_devices()
        devices = load_devices() + new_devices
        changed = bool(new_devices)
        for d in devices:
            fields = {}
            try:
                fields.update(instances.ensure(d))
            except Exception:
                log.exception("could not provision/start the instance for %s", d.get("device_id"))
            try:
                fields.update(ensure_public_url({**d, **fields}))
            except Exception:
                log.exception("could not set up a public URL for %s", d.get("device_id"))
            if not d.get("lan_host"):
                ip = _lan_ip(d)
                if ip:
                    fields["lan_host"] = ip
            if fields:
                d.update(fields)
                changed = True
            try:
                _sync_remote_link_config(d)
            except Exception:
                log.exception("could not sync remote-link config for %s", d.get("device_id"))
        if changed:
            save_devices(devices)
        return len(new_devices)


def _reconcile_forever() -> None:
    while True:
        try:
            reconcile()
        except Exception:
            log.exception("background reconcile failed")
        time.sleep(RECONCILE_INTERVAL_S)


def find_device(device_id: str) -> dict:
    for d in load_devices():
        if d["device_id"] == device_id:
            return d
    abort(404)


MAX_NAME_LEN = 40


def clean_name(raw: str) -> str:
    """A display label from user input: whitespace collapsed, no control characters. "" if nothing usable."""
    return " ".join("".join(ch for ch in (raw or "") if ch.isprintable() or ch.isspace()).split())


def relay_status(device: dict) -> dict:
    try:
        r = requests.get(f"https://{device['relay_host']}/status/{device['device_id']}", timeout=5)
        r.raise_for_status()
        return r.json()
    except requests.RequestException as e:
        return {"error": str(e)}


async def _ctl_send(device: dict, message: dict, timeout: float = 15.0) -> dict:
    uri = f"wss://{device['relay_host']}/ws/{device['device_id']}?role=ctl&token={device['token']}"
    async with websockets.connect(uri, open_timeout=10) as ws:
        await ws.send(json.dumps(message))
        return json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))


async def _push_ota(device: dict, firmware_path: str) -> dict:
    uri = f"wss://{device['relay_host']}/ws/{device['device_id']}?role=ctl&token={device['token']}"
    data = Path(firmware_path).read_bytes()
    chunk_bytes = 3072
    async with websockets.connect(uri, open_timeout=10) as ws:
        await ws.send(json.dumps({"type": "ota_start", "size": len(data)}))
        ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        if not ack.get("ok"):
            return ack
        import base64
        for i in range(0, len(data), chunk_bytes):
            chunk = data[i : i + chunk_bytes]
            await ws.send(json.dumps({"type": "ota_chunk", "data": base64.b64encode(chunk).decode()}))
            ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
            if not ack.get("ok"):
                return ack
        await ws.send(json.dumps({"type": "ota_end"}))
        return json.loads(await asyncio.wait_for(ws.recv(), timeout=15))


PAGE = """
<!doctype html><html><head><meta charset="utf-8">
<title>LEDMatrix Remote - Fleet Manager</title>
<style>
body{font:15px/1.5 system-ui,sans-serif;background:#10141a;color:#e8ebf0;margin:0;padding:24px}
h1{font-size:22px}
.card{background:#181d25;border:1px solid #2a313c;border-radius:10px;padding:18px;margin-bottom:16px;max-width:520px}
.row{display:flex;justify-content:space-between;align-items:center;margin:6px 0}
.ok{color:#5fd38d}.bad{color:#e06060}
input[type=range]{width:220px}
button,input[type=submit]{background:#6fa3ff;color:#06101f;border:0;border-radius:6px;padding:8px 14px;font-weight:600;cursor:pointer}
a{color:#6fa3ff;text-decoration:none}
.msg{color:#97a1b0;font-size:13px;margin-top:6px}
.namebar{display:flex;gap:8px;align-items:center;margin:0 0 8px}
.namebar input[type=text]{flex:1;min-width:0;background:transparent;color:#e8ebf0;border:1px solid transparent;border-radius:6px;padding:4px 8px;font:inherit;font-size:20px;font-weight:600}
.namebar input[type=text]:hover,.namebar input[type=text]:focus{border-color:#2a313c;background:#10141a;outline:none}
.namebar input[type=submit]{padding:6px 12px;background:#2a313c;color:#e8ebf0;font-weight:500}
.notice{background:#1d2a3a;border:1px solid #2f4a6b;border-radius:8px;padding:10px 14px;margin-bottom:16px;max-width:520px;font-size:14px}
.removed{max-width:520px;margin-top:28px;padding-top:12px;border-top:1px solid #2a313c}
.removed h3{font-size:15px;color:#97a1b0;margin:0 0 6px}
.removed-row{display:flex;align-items:center;gap:8px;margin:6px 0}
.removed-row form:first-child{flex:1}
.removed form{display:flex;justify-content:space-between;align-items:center;margin:0}
.removed input[type=submit]{background:#2a313c;color:#e8ebf0;font-weight:500;padding:5px 12px}
.danger{background:transparent!important;color:#e06060!important;border:1px solid #5a2a2a!important;font-weight:500!important}
.linkrow{margin:10px 0}
.linkbox{display:flex;gap:8px}
.linkbox input{flex:1;min-width:0;background:#10141a;color:#e8ebf0;border:1px solid #2a313c;border-radius:6px;padding:7px 8px;font:13px ui-monospace,monospace}
.copybtn{background:#2a313c;color:#e8ebf0;font-weight:500}
.topbar{display:flex;justify-content:space-between;align-items:center;max-width:520px}
code{background:#10141a;padding:1px 5px;border-radius:4px;font-size:12px}
</style></head><body>
<div class="topbar"><h1>LEDMatrix Remote &mdash; Fleet Manager</h1><a href="{{ url_for('logout') }}">Log out</a></div>
{% if notice %}<div class="notice">{{ notice }}</div>{% endif %}
<div class="msg" style="margin-bottom:16px">
  {% if discovery_enabled %}
  Auto-discovery: <span class="ok">on</span> &mdash; new devices registered on the relay appear here automatically.
  {% else %}
  Auto-discovery: <span class="bad">off</span> &mdash; set FLEET_ADMIN_SECRET or add fleet-manager/admin_secret.txt.
  {% endif %}
  {% if added %}Added {{ added }} new device(s) from the relay.{% endif %}
</div>
{% for d in devices %}
<div class="card">
  <form method="post" action="{{ url_for('rename_device', device_id=d.device_id) }}" class="namebar">
    <input type="text" name="name" value="{{ d.name }}" maxlength="{{ max_name_len }}" required
           aria-label="Device name" title="Click to rename this device (label only)">
    <input type="submit" value="Rename">
  </form>
  <div class="row"><span>Device online</span>
    <span class="{{ 'ok' if d.status.get('device_connected') else 'bad' }}">
      {{ 'yes' if d.status.get('device_connected') else 'no' }}</span></div>
  <div class="row"><span>This PC's stream connected</span>
    <span class="{{ 'ok' if d.status.get('pc_connected') else 'bad' }}">
      {{ 'yes' if d.status.get('pc_connected') else 'no' }}</span></div>

  <form method="post" action="{{ url_for('set_brightness', device_id=d.device_id) }}" class="row">
    <label>Brightness
      <input type="range" min="0" max="15" name="level" value="{{ d.level }}"
             oninput="this.nextElementSibling.textContent=this.value">
      <span>{{ d.level }}</span>
    </label>
    <input type="submit" value="Set">
  </form>

  <form method="post" action="{{ url_for('reboot_device', device_id=d.device_id) }}" class="row">
    <span style="color:#97a1b0;font-size:13px">Restart the panel itself (e.g. to watch the boot animation)</span>
    <input type="submit" value="Reboot device">
  </form>

  <form method="post" action="{{ url_for('rotate_display', device_id=d.device_id) }}" class="row">
    <span>Mounting: {{ 'upside-down' if d.rotate_180 else 'normal' }}</span>
    <input type="submit" value="{{ 'Un-flip' if d.rotate_180 else 'Flip 180°' }}">
  </form>

  <form method="post" action="{{ url_for('update_firmware', device_id=d.device_id) }}" enctype="multipart/form-data" class="row">
    <input type="file" name="firmware" accept=".bin" required>
    <input type="submit" value="Push update">
  </form>

  {% if d.web_ui_url %}
  <div class="row"><a href="{{ d.web_ui_url }}" target="_blank">Open this device's LEDMatrix settings &rarr;</a></div>
  {% else %}
  <div class="row"><span style="color:#97a1b0;font-size:13px">Device ID: {{ d.device_id }}</span></div>
  {% endif %}

  <div class="linkrow">
    <div class="msg" style="margin:0 0 4px">Link for this device's owner (no login; plugins and their settings only)</div>
    {% if d.public_url %}
    <div class="linkbox">
      <input type="text" readonly value="{{ d.public_url }}" aria-label="Customer link for {{ d.name }}"
             onfocus="this.select()">
      <button type="button" class="copybtn" data-copy="{{ d.public_url }}">Copy</button>
    </div>
    {% elif public_template_set %}
    <div class="msg">The link template does not produce a web address for this device; check it.</div>
    {% else %}
    <div class="msg">Not set up yet. Put <code>"public_url_template": "https://{device_id}.example.com/"</code> in
      devices.json (or set FLEET_PUBLIC_URL_TEMPLATE) once your domain is live.</div>
    {% endif %}
  </div>

  <form method="post" action="{{ url_for('factory_reset', device_id=d.device_id) }}" class="row"
        onsubmit='return confirm({{ ("Factory reset " ~ d.name ~ "? This wipes all saved settings (WiFi, relay, brightness) and the device will restart in hotspot mode.")|tojson }})'>
    <span style="color:#97a1b0;font-size:13px">Erase all settings &amp; re-enter setup mode</span>
    <input type="submit" value="Factory reset" style="background:#e06060;color:#fff">
  </form>

  <form method="post" action="{{ url_for('remove_device', device_id=d.device_id) }}" class="row"
        onsubmit='return confirm({{ ("Remove " ~ d.name ~ " from the Fleet Manager? It stops being managed here and its LEDMatrix instance is stopped and archived. The device itself is NOT reset and keeps working; you can restore it from the Removed list below.")|tojson }})'>
    <span style="color:#97a1b0;font-size:13px">Stop managing this device here</span>
    <input type="submit" value="Remove" class="danger">
  </form>

  {% if d.msg %}<div class="msg">{{ d.msg }}</div>{% endif %}
</div>
{% endfor %}
{% if removed %}
<div class="removed">
  <h3>Removed devices</h3>
  {% for r in removed %}
  <div class="removed-row">
    <form method="post" action="{{ url_for('restore_device', device_id=r.device_id) }}">
      <span>{{ r.name }} <span style="color:#97a1b0;font-size:12px">({{ r.device_id[:8] }}, removed {{ r.removed_at }})</span></span>
      <input type="submit" value="Restore">
    </form>
    <form method="post" action="{{ url_for('delete_removed_device', device_id=r.device_id) }}"
          onsubmit='return confirm({{ ("Permanently delete all of " ~ r.name ~ "'s saved settings and plugins? This cannot be undone. The device itself is not affected.")|tojson }})'>
      <input type="submit" value="Delete permanently" style="background:#e06060;color:#fff">
    </form>
  </div>
  {% endfor %}
</div>
{% endif %}
<script>
document.addEventListener('click', function (e) {
  var btn = e.target.closest('.copybtn');
  if (!btn) return;
  var text = btn.getAttribute('data-copy');
  var done = function (ok) {
    var old = btn.getAttribute('data-label') || btn.textContent;
    btn.setAttribute('data-label', old);
    btn.textContent = ok ? 'Copied!' : 'Press Ctrl+C';
    setTimeout(function () { btn.textContent = old; }, 1800);
  };
  var fallback = function () {            // plain-http pages have no navigator.clipboard
    var box = btn.parentNode.querySelector('input');
    box.focus(); box.select();
    var ok = false;
    try { ok = document.execCommand('copy'); } catch (err) {}
    done(ok);
  };
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(function () { done(true); }, fallback);
  } else {
    fallback();
  }
});
</script>
</body></html>
"""


LOGIN_PAGE = """
<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Log in - LEDMatrix Remote</title>
<style>
body{font:15px/1.5 system-ui,sans-serif;background:#10141a;color:#e8ebf0;margin:0;padding:24px}
.card{background:#181d25;border:1px solid #2a313c;border-radius:10px;padding:22px;max-width:360px;margin:12vh auto 0}
h1{font-size:20px;margin:0 0 14px}
input[type=password]{width:100%;box-sizing:border-box;background:#10141a;color:#e8ebf0;border:1px solid #2a313c;border-radius:6px;padding:10px;font:inherit;margin:6px 0 14px}
button{width:100%;background:#6fa3ff;color:#06101f;border:0;border-radius:6px;padding:10px 14px;font-weight:600;cursor:pointer}
.err{background:#2a1d1d;border:1px solid #5a2a2a;border-radius:8px;padding:8px 12px;margin-bottom:14px;font-size:14px}
</style></head><body>
<form class="card" method="post" action="{{ url_for('login') }}">
  <h1>LEDMatrix Remote &mdash; Fleet Manager</h1>
  {% if error %}<div class="err" role="alert">{{ error }}</div>{% endif %}
  <input type="hidden" name="next" value="{{ next_path }}">
  <label for="password">Admin password</label>
  <input type="password" id="password" name="password" autocomplete="current-password" autofocus required>
  <button type="submit">Log in</button>
</form></body></html>
"""


@app.after_request
def _no_store(response):
    # Pages here list device tokens' owners and controls: never let a browser or proxy keep a copy,
    # and never allow this page to be framed by another site.
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/login", methods=["GET", "POST"])
def login():
    next_path = _safe_next(request.values.get("next", "/"))
    if not ADMIN_PASSWORD:
        return render_template_string(
            LOGIN_PAGE, next_path=next_path,
            error="No admin password is set, so nobody can log in. On the PC running this, "
                  "run: python app.py set-password"), 503
    if request.method == "GET":
        if _logged_in():
            return redirect(next_path)
        return render_template_string(LOGIN_PAGE, next_path=next_path, error=None)
    if _rate_limited():
        log.warning("Too many failed Fleet Manager logins from %s", _client_ip())
        return render_template_string(
            LOGIN_PAGE, next_path=next_path, error="Too many wrong passwords. Wait a minute and try again."), 429
    given = request.form.get("password", "")
    if hmac.compare_digest(given.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8")):
        session.clear()
        session["admin"] = True
        if COOKIE_DOMAIN:
            session[INSTANCE_SESSION_FLAG] = True
        session.permanent = True
        log.info("Fleet Manager login from %s", _client_ip())
        return redirect(next_path)
    _note_failure()
    log.warning("Failed Fleet Manager login from %s", _client_ip())
    return render_template_string(LOGIN_PAGE, next_path=next_path, error="That password is not right."), 401


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@require_admin
def index():
    # Auto-discover new devices and make sure each has a running LEDMatrix instance (see reconcile()).
    added = reconcile()

    devices = load_devices()
    template = _public_url_template()
    for d in devices:
        d["public_url"] = public_url(d, template)
        d["status"] = relay_status(d)
        d["msg"] = request.args.get(f"msg_{d['device_id']}", "")
        d["level"] = 8  # fallback if the device can't be reached for its real level
        d["rotate_180"] = False
        if d["status"].get("device_connected"):
            try:
                status = asyncio.run(_ctl_send(d, {"type": "get_status"}, timeout=5.0))
                if status.get("ok") and "level" in status:
                    d["level"] = status["level"]
                    d["rotate_180"] = bool(status.get("rotate180"))
            except Exception:
                pass  # keep the fallback rather than failing the whole page
    return render_template_string(
        PAGE,
        devices=devices,
        discovery_enabled=bool(ADMIN_SECRET),
        public_template_set=bool(template),
        max_name_len=MAX_NAME_LEN,
        added=added,
        notice=request.args.get("notice", ""),
        removed=[{"device_id": i, "name": r.get("name", i), "removed_at": r.get("removed_at", "")}
                 for i, r in sorted(load_removed().items(), key=lambda kv: kv[1].get("removed_at", ""))
                 if isinstance(r, dict) and not r.get("deleted")],
    )


@app.route("/device/<device_id>/rename", methods=["POST"])
@require_admin
def rename_device(device_id):
    """Change one device's display label. Touches that device's "name" and nothing else -- not device_id, token,
    relay_host, lan_host, web_ui_url, and not any other device."""
    new_name = clean_name(request.form.get("name", ""))
    if not new_name:
        msg = "Rename failed: the name can't be empty."
    elif len(new_name) > MAX_NAME_LEN:
        msg = f"Rename failed: keep it to {MAX_NAME_LEN} characters or fewer."
    else:
        # Same lock as reconcile(): it loads, edits and saves this file in the background, and a save from there
        # that began before this one would otherwise put the old name back.
        with _reconcile_lock:
            devices = load_devices()
            target = next((d for d in devices if d["device_id"] == device_id), None)
            if target is None:
                abort(404)
            if target.get("name") != new_name:
                target["name"] = new_name
                save_devices(devices)
        msg = f"Renamed to {new_name}."
    return redirect(url_for("index", **{f"msg_{device_id}": msg}))


@app.route("/device/<device_id>/remove", methods=["POST"])
@require_admin
def remove_device(device_id):
    """Take a device out of the Fleet Manager: forget it, stop its LEDMatrix instance and archive that instance.

    The device itself is not touched (no factory reset) and stays registered on the relay; it is just not managed
    here any more, and reconcile() will not add it back (see load_removed).
    """
    with _reconcile_lock:
        devices = load_devices()
        target = next((d for d in devices if d["device_id"] == device_id), None)
        if target is None:
            abort(404)
        name = target.get("name") or device_id
        # Record the removal BEFORE changing devices.json: if anything below fails half way, the device is at worst
        # still listed, never listed again after it was removed.
        removed = load_removed()
        removed[device_id] = {"name": name, "removed_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        save_removed(removed)
        save_devices([d for d in devices if d["device_id"] != device_id])
        problem = ""
        archived = None
        try:
            instances.stop(device_id)
            archived = instances.archive(device_id)
        except Exception as e:  # noqa: BLE001 - report it, the device is removed either way
            log.exception("removed %s but could not clean up its instance", device_id)
            problem = str(e)
    msg = f"Removed {name}."
    if archived:
        msg += f" Its LEDMatrix instance was stopped and its settings archived in {archived}."
    if problem:
        msg += f" Its LEDMatrix instance could not be fully cleaned up ({problem}); it can be deleted by hand."
    return redirect(url_for("index", notice=msg))


@app.route("/removed/<device_id>/restore", methods=["POST"])
@require_admin
def restore_device(device_id):
    """Undo a removal: forget that the device was removed, so the next reconcile adds it back from the relay."""
    with _reconcile_lock:
        removed = load_removed()
        entry = removed.pop(device_id, None)
        if entry is None:
            abort(404)
        save_removed(removed)
    reconcile()  # takes the lock itself; re-adds the device (with a fresh instance) if the relay still lists it
    name = entry.get("name") or ""
    with _reconcile_lock:
        devices = load_devices()
        target = next((d for d in devices if d["device_id"] == device_id), None)
        if target is not None and name and target.get("name") != name:
            target["name"] = name
            save_devices(devices)
    if target is not None:
        msg = f"Restored {name or device_id}. It has a fresh LEDMatrix instance; the old one is still in instances/_removed."
    else:
        msg = f"{name or device_id} will reappear as soon as the relay lists it."
    return redirect(url_for("index", notice=msg))


@app.route("/removed/<device_id>/delete", methods=["POST"])
@require_admin
def delete_removed_device(device_id):
    """Permanently delete a removed device's archived settings and plugins, and forget that it was removed.

    Only for a device that is in the Removed list, like restore_device. Deletes every instances/_removed/<device_id>-*
    archive (see instances.archived_folders for exactly which), then drops the entry, so it leaves the list and
    Restore is no longer possible. The relay registration and the token are not touched, and neither is the device.
    """
    if not instances.valid_device_id(device_id):
        abort(404)
    with _reconcile_lock:
        removed = load_removed()
        entry = removed.get(device_id)
        if not isinstance(entry, dict):
            abort(404)
        name = entry.get("name") or device_id
        deleted, failures = instances.delete_archives(device_id)
        if failures:
            # Keep the entry: it is the only way back to this screen to try again. Some folders may already be gone.
            log.error("could not fully delete the archives of %s: %s", device_id, failures)
            msg = (f"Could not delete everything saved for {name} ({len(deleted)} of {len(deleted) + len(failures)} "
                   f"folders removed; {failures[0][1]}). It is still listed under Removed devices: close anything "
                   f"using those folders and try again.")
            return redirect(url_for("index", notice=msg))
        # Keep the device_id itself in `removed` (never pop it) so discover_devices() keeps excluding it -- the
        # relay registration and token are never touched, so without this the very next reconcile() would see it
        # as "new" again and re-add it right back, undoing the whole point of removing it. Only the archives and
        # the "show it in the Removed list" flag go away.
        entry["deleted"] = True
        removed[device_id] = entry
        save_removed(removed)
    count = f"{len(deleted)} saved folder{'s' if len(deleted) != 1 else ''}" if deleted else "no saved folders"
    msg = f"Permanently deleted {name} ({count}). The device itself was not touched."
    if instances.instance_dir(device_id).exists():
        # The earlier removal could not archive it (see remove_device), so it was never in _removed.
        msg += f" Note: instances/{device_id} still exists (it could not be archived earlier); delete it by hand."
    return redirect(url_for("index", notice=msg))


@app.route("/device/<device_id>/brightness", methods=["POST"])
@require_admin
def set_brightness(device_id):
    device = find_device(device_id)
    level = int(request.form.get("level", 8))
    ack = asyncio.run(_ctl_send(device, {"type": "set_brightness", "level": level}))
    return redirect(url_for("index", **{f"msg_{device_id}": f"Brightness: {ack}"}))


@app.route("/device/<device_id>/reboot", methods=["POST"])
@require_admin
def reboot_device(device_id):
    """Restart the ESP32 itself (not its LEDMatrix instance) -- e.g. to watch the boot animation again."""
    device = find_device(device_id)
    ack = asyncio.run(_ctl_send(device, {"type": "reboot"}, timeout=10.0))
    return redirect(url_for("index", **{f"msg_{device_id}": f"Reboot: {ack}"}))


@app.route("/device/<device_id>/rotate", methods=["POST"])
@require_admin
def rotate_display(device_id):
    """Flip the panel 180 degrees (for a panel mounted upside-down).

    Applied on the ESP32 itself (see display.h's rotate180_, applied in
    show()/showRGB888()) rather than as a PC-side image transform, so it
    covers everything the panel shows -- the boot animation and waiting
    screen included, not just PC-streamed plugin content. Takes effect live,
    no restart needed.
    """
    device = find_device(device_id)
    status = asyncio.run(_ctl_send(device, {"type": "get_status"}, timeout=5.0))
    now_flipped = not (isinstance(status, dict) and status.get("rotate180"))
    ack = asyncio.run(_ctl_send(device, {"type": "set_rotation", "rotate180": now_flipped}))
    state = "upside-down" if now_flipped else "normal"
    return redirect(url_for("index", **{f"msg_{device_id}": f"Flip 180: now {state} ({ack})"}))


@app.route("/device/<device_id>/update", methods=["POST"])
@require_admin
def update_firmware(device_id):
    device = find_device(device_id)
    f = request.files["firmware"]
    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as tmp:
        f.save(tmp.name)
        tmp_path = tmp.name
    try:
        ack = asyncio.run(_push_ota(device, tmp_path))
    finally:
        os.unlink(tmp_path)
    return redirect(url_for("index", **{f"msg_{device_id}": f"Update: {ack}"}))


@app.route("/device/<device_id>/factory_reset", methods=["POST"])
@require_admin
def factory_reset(device_id):
    device = find_device(device_id)
    try:
        ack = asyncio.run(_ctl_send(device, {"type": "factory_reset"}, timeout=10.0))
    except Exception as e:
        ack = {"ok": False, "message": str(e)}
    return redirect(url_for("index", **{f"msg_{device_id}": f"Factory reset: {ack}"}))


def set_password_cli() -> int:
    """`python app.py set-password`: write admin_password.txt (the file is gitignored). Restart to apply it."""
    pw = getpass.getpass("New admin password: ")
    if len(pw) < MIN_PASSWORD_LEN:
        print(f"Use at least {MIN_PASSWORD_LEN} characters.")
        return 1
    if pw != pw.strip():
        print("The password cannot start or end with a space.")
        return 1
    if getpass.getpass("Again: ") != pw:
        print("They do not match.")
        return 1
    ADMIN_PASSWORD_PATH.write_text(pw + "\n", encoding="utf-8")
    print(f"Saved to {ADMIN_PASSWORD_PATH}. Restart the Fleet Manager to use it. Each device's LEDMatrix instance "
          f"learns the password when it is started, so a running instance keeps the old one until it is restarted.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "set-password":
        sys.exit(set_password_cli())
    if not ADMIN_PASSWORD:
        print("WARNING: no admin password is set, so the Fleet Manager cannot be used (every page redirects to a "
              "login that cannot succeed). Run: python app.py set-password", file=sys.stderr)
    threading.Thread(target=_reconcile_forever, name="reconcile", daemon=True).start()
    app.run(host="0.0.0.0", port=5050, debug=False)
