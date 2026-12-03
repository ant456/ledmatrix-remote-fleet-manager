"""LEDMatrix Remote Fleet Manager (M5, first pass).

A small local control page for the gift devices: online status (via the
relay's /status/<id>), remote brightness and firmware-update actions (via
the relay's "ctl" role -- same protocol relay-worker/push_ota.py and
set_brightness.py use from the command line), and a link out to each
device's own LEDMatrix instance for full plugin/content configuration
(deliberately not reimplemented here -- see the project plan).

Run: python app.py  (serves http://localhost:5050)
"""
import asyncio
import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path

import requests
import websockets
from flask import Flask, abort, redirect, render_template_string, request, url_for

import instances

app = Flask(__name__)
log = logging.getLogger("fleet-manager")
DEVICES_PATH = Path(__file__).resolve().parent / "devices.json"
RELAY_HOST = os.environ.get("RELAY_HOST", "ledmatrix-relay.narberthfire.workers.dev")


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
    # Write-then-rename, so a crash mid-write can never leave a truncated devices.json (it holds every token).
    tmp = DEVICES_PATH.with_name(DEVICES_PATH.name + ".tmp")
    tmp.write_text(json.dumps({"devices": devices}, indent=2) + "\n")
    os.replace(tmp, DEVICES_PATH)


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
    3. devices.json gets that instance's web UI link, and the device's LAN address once it is known.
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
            if not d.get("lan_host"):
                ip = _lan_ip(d)
                if ip:
                    fields["lan_host"] = ip
            if fields:
                d.update(fields)
                changed = True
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
.removed form{display:flex;justify-content:space-between;align-items:center;margin:6px 0}
.removed input[type=submit]{background:#2a313c;color:#e8ebf0;font-weight:500;padding:5px 12px}
.danger{background:transparent!important;color:#e06060!important;border:1px solid #5a2a2a!important;font-weight:500!important}
</style></head><body>
<h1>LEDMatrix Remote &mdash; Fleet Manager</h1>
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

  <form method="post" action="{{ url_for('update_firmware', device_id=d.device_id) }}" enctype="multipart/form-data" class="row">
    <input type="file" name="firmware" accept=".bin" required>
    <input type="submit" value="Push update">
  </form>

  {% if d.web_ui_url %}
  <div class="row"><a href="{{ d.web_ui_url }}" target="_blank">Open this device's LEDMatrix settings &rarr;</a></div>
  {% else %}
  <div class="row"><span style="color:#97a1b0;font-size:13px">Device ID: {{ d.device_id }}</span></div>
  {% endif %}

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
  <form method="post" action="{{ url_for('restore_device', device_id=r.device_id) }}">
    <span>{{ r.name }} <span style="color:#97a1b0;font-size:12px">({{ r.device_id[:8] }}, removed {{ r.removed_at }})</span></span>
    <input type="submit" value="Restore">
  </form>
  {% endfor %}
</div>
{% endif %}
</body></html>
"""


@app.route("/")
def index():
    # Auto-discover new devices and make sure each has a running LEDMatrix instance (see reconcile()).
    added = reconcile()

    devices = load_devices()
    for d in devices:
        d["status"] = relay_status(d)
        d["msg"] = request.args.get(f"msg_{d['device_id']}", "")
        d["level"] = 8  # fallback if the device can't be reached for its real level
        if d["status"].get("device_connected"):
            try:
                status = asyncio.run(_ctl_send(d, {"type": "get_status"}, timeout=5.0))
                if status.get("ok") and "level" in status:
                    d["level"] = status["level"]
            except Exception:
                pass  # keep the fallback rather than failing the whole page
    return render_template_string(
        PAGE,
        devices=devices,
        discovery_enabled=bool(ADMIN_SECRET),
        max_name_len=MAX_NAME_LEN,
        added=added,
        notice=request.args.get("notice", ""),
        removed=[{"device_id": i, "name": r.get("name", i), "removed_at": r.get("removed_at", "")}
                 for i, r in sorted(load_removed().items(), key=lambda kv: kv[1].get("removed_at", ""))
                 if isinstance(r, dict)],
    )


@app.route("/device/<device_id>/rename", methods=["POST"])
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


@app.route("/device/<device_id>/brightness", methods=["POST"])
def set_brightness(device_id):
    device = find_device(device_id)
    level = int(request.form.get("level", 8))
    ack = asyncio.run(_ctl_send(device, {"type": "set_brightness", "level": level}))
    return redirect(url_for("index", **{f"msg_{device_id}": f"Brightness: {ack}"}))


@app.route("/device/<device_id>/update", methods=["POST"])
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
def factory_reset(device_id):
    device = find_device(device_id)
    try:
        ack = asyncio.run(_ctl_send(device, {"type": "factory_reset"}, timeout=10.0))
    except Exception as e:
        ack = {"ok": False, "message": str(e)}
    return redirect(url_for("index", **{f"msg_{device_id}": f"Factory reset: {ack}"}))


if __name__ == "__main__":
    threading.Thread(target=_reconcile_forever, name="reconcile", daemon=True).start()
    app.run(host="0.0.0.0", port=5050, debug=False)
