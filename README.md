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

## Login (required before this goes on the internet)

Every page needs the admin password; there is one shared password (this is a one-person household tool).

```powershell
.\.venv\Scripts\python.exe app.py set-password     # writes admin_password.txt (gitignored), min 8 characters
.\.venv\Scripts\python.exe app.py                  # restart to pick up a new password
```

Or set `FLEET_ADMIN_PASSWORD` instead of the file. Until a password exists the page is locked (every route
redirects to a login that cannot succeed). Sessions are signed cookies (`SameSite=Lax`, `HttpOnly`, 30 days); the
signing key is kept in `session_secret.txt` (gitignored) so logins survive a restart, and changing the password
signs everyone out. Wrong passwords are limited to 5 a minute per visitor.

| Setting | Meaning |
|---|---|
| `FLEET_COOKIE_SECURE=1` | Set once you reach it over `https://` (the Cloudflare Tunnel), so the cookie is never sent in the clear. |
| `FLEET_COOKIE_DOMAIN=.example.com` | Only if Fleet Manager and the per-device pages are subdomains of one domain: one login then covers all of them. Leave unset otherwise (host-only cookie, separate logins). |
| `FLEET_GUEST_INSTALLS` | What a recipient may do about plugins: `all` (default: install, uninstall, update, install from a GitHub URL), `store` (curated Plugin Store only) or `none`. |

## Links for gift recipients

Each device card shows the address to hand to that device's owner, with a Copy button. It comes from one template,
set once your domain and tunnel are live, either in `devices.json` (kept when the file is rewritten):

```json
{ "public_url_template": "https://{device_id}.example.com/", "devices": [ ... ] }
```

or as `FLEET_PUBLIC_URL_TEMPLATE`. Placeholders: `{device_id}`, `{short_id}` (first 8 characters), `{name}` (the device
name as a hostname-safe slug) and `{port}` (that device's instance port). Only `http(s)://` results are shown.

That link needs no login and opens only the **customer** view of the device's own LEDMatrix page: Overview and the Plugin
Manager (browse the store, configure installed plugins). Settings, Logs, Config Editor, backups, Wi-Fi and every system
action (update, restart, reboot, shutdown) are admin-only: visiting one shows the login form, and the server refuses the
request without the admin password whatever the page shows. Every instance the Fleet Manager starts runs this way
(`LEDMATRIX_GUEST_MODE=1`), including before a password has been set.

**Not covered:** an instance you start by hand (such as the one on port 5000) is not in guest mode unless you set the same
`LEDMATRIX_GUEST_MODE` / `LEDMATRIX_ADMIN_PASSWORD_HASH` variables for it. Don't point a tunnel at it until you have.
A plugin's own web portal (the "Open Portal" link, its own port) is a separate server with its own rules.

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
