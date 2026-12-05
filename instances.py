"""Per-device LEDMatrix instances, provisioned and run automatically.

Every gift device gets its own LEDMatrix instance (its own config, plugins, web UI and display process) so its
content can be configured independently -- but all instances share ONE checkout (``upstream-ledmatrix``) and ONE
virtualenv. Per device, only a small folder is created:

    upstream-ledmatrix/instances/<device_id>/
        config.json            generated from instance_config.template.json
        config_secrets.json, saved_repositories.json, uninstalled_plugins.json, backups/   (beside config.json)
        plugin-repos/          this device's own plugins (a copy of the built-in set, ~4 MB)
        instance.json          device id + the web UI port picked for it (the port registry)
        data/{tmp,cache,logs,pids}/

Each instance's two processes (``pythonw run.py -e`` and ``pythonw web_interface/app.py``) are started from the
shared checkout with environment variables that point them at their own folder:

    LEDMATRIX_CONFIG_PATH  instances/<id>/config.json       (src/config_manager.py via src/instance_paths.py)
    LEDMATRIX_DATA_DIR     instances/<id>/data              (logs, PID files, operation history)
    LEDMATRIX_WEB_PORT     the picked port                  (web_interface/app.py)
    LEDMATRIX_CACHE_DIR    instances/<id>/data/cache        (src/cache_manager.py)
    TEMP / TMP             instances/<id>/data/tmp          (the display<->web control port, preview image and
                                                             status files all live under the OS temp dir)

This module is "launch and track N instances"; web_interface/windows_process_control.py in the checkout is "manage
my own single instance's processes" -- a different job. Because the instance's data dir is passed through
LEDMATRIX_DATA_DIR, that module's Start/Stop/Restart buttons inside an instance's web UI use the same PID files.

The checkout's own config/config.json is the "primary" instance (port 5000), run by hand. ``ensure`` leaves the
device it points at alone, so the two never fight over one device's relay connection.
"""
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional

import psutil

FLEET_DIR = Path(__file__).resolve().parent
SHARED_ROOT = Path(os.environ.get("LEDMATRIX_ROOT") or (FLEET_DIR.parent / "upstream-ledmatrix")).resolve()
INSTANCES_DIR = SHARED_ROOT / "instances"
TEMPLATE_PATH = FLEET_DIR / "instance_config.template.json"

FIRST_PORT = 5001
#: 5000 is the primary instance; 5050 is the Fleet Manager itself.
RESERVED_PORTS = {5000, 5050}

# One provisioning/start at a time: the page-load trigger and the background check must not both create the same
# instance or start the same process twice.
_lock = threading.RLock()


#: What a device id may look like. The relay accepts any string from any caller, and the id becomes a folder name
#: here, so anything that could climb out of instances/ (path separators, "..") must never get that far. Real ids are
#: 16 hex characters; this allows a little more than that, but nothing that is a path.
_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def valid_device_id(device_id) -> bool:
    return isinstance(device_id, str) and bool(_DEVICE_ID_RE.match(device_id))


def instance_dir(device_id: str) -> Path:
    if not valid_device_id(device_id):
        raise ValueError(f"not a valid device id: {device_id!r}")
    return INSTANCES_DIR / device_id


def _python_exe(name: str) -> Path:
    return SHARED_ROOT / ".venv" / "Scripts" / name


def primary_device_id() -> str:
    """The device the checkout's own config/config.json streams to (the hand-run instance on port 5000)."""
    try:
        cfg = json.loads((SHARED_ROOT / "config" / "config.json").read_text(encoding="utf-8"))
        return str(cfg["display"]["remote_esp32"].get("device_id", ""))
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def host_ip() -> str:
    """This PC's LAN address, for the web UI links (FLEET_HOST_IP overrides)."""
    override = os.environ.get("FLEET_HOST_IP", "").strip()
    if override:
        return override
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # sends nothing; only asks the OS which interface it would use
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# -- the port registry ----------------------------------------------------------------------------

def _read_meta(device_id: str) -> Optional[dict]:
    try:
        return json.loads((instance_dir(device_id) / "instance.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def used_ports() -> set:
    ports = set(RESERVED_PORTS)
    if INSTANCES_DIR.exists():
        for d in INSTANCES_DIR.iterdir():
            meta = _read_meta(d.name) if d.is_dir() else None
            if meta and isinstance(meta.get("port"), int):
                ports.add(meta["port"])
    return ports


def _port_free(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("0.0.0.0", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def pick_port() -> int:
    """The next web UI port: from 5001 up, not claimed by another instance and not in use by anything else."""
    taken = used_ports()
    port = FIRST_PORT
    while port in taken or not _port_free(port):
        port += 1
    return port


# -- provisioning ---------------------------------------------------------------------------------

def is_provisioned(device_id: str) -> bool:
    d = instance_dir(device_id)
    return (d / "config.json").exists() and (d / "instance.json").exists()


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=4) + "\n", encoding="utf-8")


def _ignore_caches(_dir, names):
    return [n for n in names if n == "__pycache__"]


def _build_config(device: dict, d: Path, seed_from: Optional[Path]) -> dict:
    """This device's config.json: the adopted instance's own, or the template, with its identity filled in."""
    if seed_from is not None:
        cfg = json.loads((seed_from / "config" / "config.json").read_text(encoding="utf-8"))
    else:
        cfg = json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))
    display = cfg.setdefault("display", {})
    display.setdefault("hardware", {})["backend"] = "remote_esp32"
    remote = display.setdefault("remote_esp32", {})
    remote["relay_url"] = device.get("relay_host") or remote.get("relay_url", "")
    remote["device_id"] = device["device_id"]
    remote["token"] = device["token"]
    remote.setdefault("target_fps", 10)
    # Absolute, so it never resolves against the shared checkout: each instance installs/removes its own plugins.
    cfg.setdefault("plugin_system", {})["plugins_directory"] = str(d / "plugin-repos")
    return cfg


def _copy_seed_files(seed_from: Path, d: Path) -> Path:
    """Bring an adopted standalone instance's own files across. Returns its plugin directory."""
    for name in ("config_secrets.json", "saved_repositories.json", "uninstalled_plugins.json",
                 "font_overrides.json"):
        if (seed_from / "config" / name).exists():
            shutil.copy2(seed_from / "config" / name, d / name)
    if (seed_from / "config" / "backups").exists():
        shutil.copytree(seed_from / "config" / "backups", d / "backups", dirs_exist_ok=True)
    if (seed_from / "data" / "operation_history.json").exists():
        shutil.copy2(seed_from / "data" / "operation_history.json", d / "data" / "operation_history.json")
    if (seed_from / "data" / "cache").exists():
        shutil.copytree(seed_from / "data" / "cache", d / "data" / "cache", dirs_exist_ok=True)
    return seed_from / "plugin-repos"


def provision(device: dict, seed_from: Optional[Path] = None, port: Optional[int] = None) -> dict:
    """Create ``instances/<device_id>/`` ready to run. ``seed_from`` adopts an existing standalone copy instead.

    Never overwrites: an already-provisioned instance is returned as it is.
    """
    device_id = device["device_id"]
    with _lock:
        if is_provisioned(device_id):
            return _read_meta(device_id) or {}
        d = instance_dir(device_id)
        port = port or pick_port()
        for sub in ("tmp", "cache", "logs", "pids"):
            (d / "data" / sub).mkdir(parents=True, exist_ok=True)

        _write_json(d / "config.json", _build_config(device, d, seed_from))

        if seed_from is not None:
            plugins_src = _copy_seed_files(seed_from, d)
        else:
            plugins_src = SHARED_ROOT / "plugin-repos"
            for name, src in (("config_secrets.json", "config_secrets.template.json"),
                              ("saved_repositories.json", "saved_repositories.json")):
                if (SHARED_ROOT / "config" / src).exists():
                    shutil.copy2(SHARED_ROOT / "config" / src, d / name)
        if plugins_src.exists():
            shutil.copytree(plugins_src, d / "plugin-repos", ignore=_ignore_caches, dirs_exist_ok=True)
        else:
            (d / "plugin-repos").mkdir(exist_ok=True)

        meta = {"device_id": device_id, "name": device.get("name", ""), "port": port,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "adopted_from": str(seed_from) if seed_from else None}
        _write_json(d / "instance.json", meta)  # written last: its presence means "fully provisioned"
        return meta


# -- running --------------------------------------------------------------------------------------

#: Extra environment for every instance process, set by app.py at startup: guest mode, the admin password hash and
#: the cookie settings (see "Login" there and web_interface/auth.py in the LEDMatrix checkout).
EXTRA_ENV: Dict[str, str] = {}


def env_for(device_id: str, port: int) -> Dict[str, str]:
    d = instance_dir(device_id)
    env = os.environ.copy()
    # The Fleet Manager's own settings never reach an instance: FLEET_ADMIN_PASSWORD, FLEET_SESSION_SECRET and
    # FLEET_ADMIN_SECRET (the relay's) are credentials, and an instance runs third-party plugin code.
    for key in [k for k in env if k.upper().startswith("FLEET_")]:
        del env[key]
    env.update(EXTRA_ENV)
    env.update({
        "LEDMATRIX_CONFIG_PATH": str(d / "config.json"),
        "LEDMATRIX_DATA_DIR": str(d / "data"),
        "LEDMATRIX_WEB_PORT": str(port),
        "LEDMATRIX_CACHE_DIR": str(d / "data" / "cache"),
        "TEMP": str(d / "data" / "tmp"),
        "TMP": str(d / "data" / "tmp"),
    })
    return env


def _pid_file(device_id: str, which: str) -> Path:
    return instance_dir(device_id) / "data" / "pids" / f"{which}.pid"


def _read_pid(path: Path) -> Optional[int]:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def _alive(pid: Optional[int], needle: str) -> bool:
    """Is ``pid`` a live process whose command line mentions ``needle`` (guards against a reused PID)?"""
    if not pid:
        return False
    try:
        p = psutil.Process(pid)
        return p.is_running() and p.status() != psutil.STATUS_ZOMBIE and needle in " ".join(p.cmdline())
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False


def _port_listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def status(device_id: str) -> dict:
    meta = _read_meta(device_id)
    if not meta or not is_provisioned(device_id):
        return {"provisioned": False, "port": None, "display": False, "web": False}
    port = meta["port"]
    return {
        "provisioned": True,
        "port": port,
        "display": _alive(_read_pid(_pid_file(device_id, "display")), "run.py"),
        # A listening port counts too: an instance's own "Restart Web Service" button briefly has no tracked PID.
        "web": _alive(_read_pid(_pid_file(device_id, "web")), "app.py") or _port_listening(port),
    }


def _spawn(device_id: str, args, which: str, port: int) -> int:
    d = instance_dir(device_id)
    log = open(d / "data" / "logs" / f"{which}.log", "a", encoding="utf-8")
    # Detached with no console: nothing pops up, and the process outlives the Fleet Manager.
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW
    proc = subprocess.Popen(args, cwd=str(SHARED_ROOT), env=env_for(device_id, port), stdout=log,
                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags,
                            close_fds=True)
    log.close()  # the child holds its own handle
    _pid_file(device_id, which).write_text(str(proc.pid))
    return proc.pid


def start(device_id: str) -> dict:
    """Start whichever of the instance's two processes is not running. Returns what was started."""
    with _lock:
        st = status(device_id)
        if not st["provisioned"]:
            raise RuntimeError(f"{device_id} is not provisioned")
        pythonw = str(_python_exe("pythonw.exe"))
        started = {}
        if not st["display"]:
            started["display"] = _spawn(device_id, [pythonw, "run.py", "-e"], "display", st["port"])
        if not st["web"]:
            started["web"] = _spawn(device_id, [pythonw, "web_interface/app.py"], "web", st["port"])
        return started


def _kill_tree(pid: int, timeout: float = 5.0) -> None:
    try:
        root = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    procs = root.children(recursive=True) + [root]
    for p in procs:
        try:
            p.terminate()
        except psutil.NoSuchProcess:
            pass
    # psutil.wait_procs() can raise AccessDenied on Windows for a process that is already on its way out, so wait by
    # polling for the PIDs instead, then force-kill whatever is still there.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and any(psutil.pid_exists(p.pid) for p in procs):
        time.sleep(0.1)
    for p in procs:
        try:
            if psutil.pid_exists(p.pid):
                p.kill()
        except psutil.Error:
            pass


def stop(device_id: str) -> None:
    with _lock:
        for which, needle in (("display", "run.py"), ("web", "app.py")):
            pid = _read_pid(_pid_file(device_id, which))
            if _alive(pid, needle):
                _kill_tree(pid)
            _pid_file(device_id, which).unlink(missing_ok=True)


def archive(device_id: str) -> Optional[Path]:
    """Move a stopped instance's folder to instances/_removed/<device_id>-<timestamp>/. None if it has no folder.

    Archived, not deleted: it holds the device's plugin choices and settings, which are worth keeping if the removal
    was a mistake. The _removed folder has no instance.json of its own, so nothing treats it as an instance and the
    port the instance had is free again. Stop the instance first: Windows will not move a folder with open files.
    """
    with _lock:
        d = instance_dir(device_id)
        if not d.exists():
            return None
        dest_root = INSTANCES_DIR / "_removed"
        dest_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        dest = dest_root / f"{device_id}-{stamp}"
        n = 1
        while dest.exists():  # removed twice within a second: never move onto an existing archive
            n += 1
            dest = dest_root / f"{device_id}-{stamp}-{n}"
        for attempt in range(6):
            try:
                os.replace(d, dest)
                return dest
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.5)  # a just-killed process can hold its files for a moment
        return None


#: What archive() appends to a device id: -YYYYMMDD-HHMMSS, plus -2, -3... for removals within one second.
_ARCHIVE_SUFFIX = r"-\d{8}-\d{6}(?:-\d+)?"


def archived_folders(device_id: str) -> list:
    """The folders under instances/_removed/ that archive() made for exactly this device, oldest first.

    Matched by the full archive name, not by a ``<device_id>-*`` glob: ids may contain "-", so that glob for "abc"
    would also catch the archives of a different device called "abc-def". Symlinks are ignored, never followed.
    """
    if not valid_device_id(device_id):
        raise ValueError(f"not a valid device id: {device_id!r}")
    root = INSTANCES_DIR / "_removed"
    if not root.is_dir():
        return []
    pattern = re.compile(re.escape(device_id) + _ARCHIVE_SUFFIX)
    return sorted(p for p in root.iterdir() if pattern.fullmatch(p.name) and p.is_dir() and not p.is_symlink())


def _make_writable_and_retry(func, path, _exc) -> None:
    # rmtree cannot delete a read-only file on Windows, and a plugin's .git folder is full of them.
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _rmtree(path: Path) -> None:
    kwargs = {"onexc": _make_writable_and_retry} if sys.version_info >= (3, 12) else {"onerror": _make_writable_and_retry}
    for attempt in range(4):
        try:
            shutil.rmtree(path, **kwargs)
            return
        except OSError:
            if attempt == 3:
                raise
            time.sleep(0.5)  # a just-stopped process can hold its files for a moment


def delete_archives(device_id: str) -> tuple:
    """Permanently delete every archived instance folder of this device. Returns (deleted names, failures).

    ``failures`` is a list of (name, reason). One folder failing does not stop the others: the caller keeps the
    device listed as removed while anything is left, so the delete can be tried again.
    """
    with _lock:
        deleted, failures = [], []
        for folder in archived_folders(device_id):
            try:
                _rmtree(folder)
                deleted.append(folder.name)
            except OSError as e:
                failures.append((folder.name, str(e)))
        return deleted, failures


# -- the one call the Fleet Manager makes ---------------------------------------------------------

def ensure(device: dict) -> dict:
    """Make sure ``device`` has a provisioned, running instance. Returns the devices.json fields to update.

    Safe to call as often as you like. Never touches the primary instance's device.
    """
    device_id = device["device_id"]
    if device_id == primary_device_id():
        return {}
    with _lock:
        if not is_provisioned(device_id):
            provision(device)
        start(device_id)
        meta = _read_meta(device_id) or {}
        url = f"http://{host_ip()}:{meta['port']}"
        return {} if device.get("web_ui_url") == url else {"web_ui_url": url}
