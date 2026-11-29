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
copy devices.json.example devices.json
# edit devices.json: name, device_id/token (from the device's GET /api/identity),
# relay_host, lan_host, web_ui_url (that device's LEDMatrix instance)
.\.venv\Scripts\python.exe app.py
```

Serves `http://localhost:5050` — reachable from any device on your LAN at
`http://<this-pc's-LAN-IP>:5050` (Flask binds to all interfaces).

`devices.json` holds real device tokens — it's gitignored; `devices.json.example`
is the template.
