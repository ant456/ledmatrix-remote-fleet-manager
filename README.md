# LEDMatrix Remote — Fleet Manager

A small control page for your gift devices: live online status, remote
brightness, and firmware updates — all through
[ledmatrix-remote-relay](https://github.com/ant456/ledmatrix-remote-relay)'s
`ctl` channel, so it works whether a device is on your LAN or only
reachable through the relay (i.e. already shipped to someone else's
house). Links out to each device's own LEDMatrix web UI for plugin/content
configuration, which this deliberately doesn't reimplement.

Part of LEDMatrix Remote, alongside
[ledmatrix-remote-esp32](https://github.com/ant456/ledmatrix-remote-esp32)
(the device firmware) and
[ledmatrix-remote-relay](https://github.com/ant456/ledmatrix-remote-relay).

## Setup

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install flask requests websockets
copy devices.json.example devices.json   # optional now — see auto-discovery below
.\.venv\Scripts\python.exe app.py
```

Serves `http://localhost:5050` — reachable from any device on your LAN at
`http://<this-pc's-LAN-IP>:5050` (Flask binds to all interfaces).

`devices.json` holds real device tokens — it's gitignored; `devices.json.example`
is the template.

## Auto-discovery

Devices running firmware that self-registers with the relay are added to
`devices.json` automatically the first time the Fleet Manager page loads — no
manual editing needed. Each new device gets a default name (`Device <id-prefix>`);
rename it in `devices.json` if you like (the file is rewritten in place).

This works by calling the relay's `GET /admin/devices` endpoint (which lists
every registered device), so the Fleet Manager needs the relay **admin secret**.
It looks for it in this order:

1. `FLEET_ADMIN_SECRET` environment variable, or
2. `fleet-manager/admin_secret.txt`, or
3. `../relay-worker/admin_secret.txt` (the same file the relay uses locally).

All of those are gitignored. If none is found, discovery is simply off and the
UI shows an "Auto-discovery: off" banner — the rest of the page still works.

## Per-device LEDMatrix instances (automatic)

Every device also gets its own LEDMatrix instance (its own plugins/config/web UI), provisioned and started by the
Fleet Manager the moment the device is discovered -- no folder copying, no port picking, no config editing. All
instances share one `upstream-ledmatrix` checkout and one virtualenv; each lives in
`upstream-ledmatrix/instances/<device_id>/`. See `instances.py` for the layout and the environment variables used to
keep them apart. Settings: `LEDMATRIX_ROOT` (checkout location, default `../upstream-ledmatrix`) and
`FLEET_HOST_IP` (the address used in the web UI links, default: this PC's LAN address). Needs `psutil`
(`pip install psutil` in this venv).
