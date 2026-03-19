#!/usr/bin/env python3
"""
KALI-PR ADB Toolkit — Flask Backend
Runs on the KALI-PR machine, exposes ADB commands as REST API.
Browser connects via Tailscale IP:5000.
Z Fold 6 connects via USB or TCP/IP (adb tcpip / adb connect).
"""

import os
import re
import time
import uuid
import shlex
import base64
import tempfile
import threading
import subprocess
from pathlib import Path
from flask import Flask, request, jsonify, send_file, Response, stream_with_context
from flask_cors import CORS
from werkzeug.utils import secure_filename

app = Flask(__name__, static_folder="static")
CORS(app)

# ── paths ──────────────────────────────────────────────────────────────────────
BASE_DIR     = Path(__file__).parent
UPLOADS_DIR  = BASE_DIR / "uploads"
SCREENSHOTS_DIR = BASE_DIR / "static" / "screenshots"
SCREENRECORDS_DIR = BASE_DIR / "static" / "screenrecords"
PULLS_DIR    = BASE_DIR / "static" / "pulls"

for d in (UPLOADS_DIR, SCREENSHOTS_DIR, SCREENRECORDS_DIR, PULLS_DIR):
    d.mkdir(parents=True, exist_ok=True)

# active screen-record process keyed by device serial
_screenrecord_procs: dict[str, subprocess.Popen] = {}
_screenrecord_paths: dict[str, str] = {}          # device → remote path on device


# ── helpers ────────────────────────────────────────────────────────────────────

def _run(args: list[str], timeout: int = 30) -> tuple[int, str, str]:
    """Run a command, return (returncode, stdout, stderr)."""
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        return 1, "", "Command timed out"
    except FileNotFoundError as e:
        return 1, "", str(e)


def _adb(serial: str, *args) -> tuple[int, str, str]:
    """Run an adb command targeting a specific device serial."""
    if serial:
        return _run(["adb", "-s", serial] + list(args))
    return _run(["adb"] + list(args))


def _devices() -> list[dict]:
    """Return list of {serial, state, model} for every attached device."""
    rc, out, _ = _run(["adb", "devices", "-l"])
    devices = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if not line or "offline" in line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial = parts[0]
        state  = parts[1]
        model  = ""
        for p in parts[2:]:
            if p.startswith("model:"):
                model = p[6:]
                break
        devices.append({"serial": serial, "state": state, "model": model or serial})
    return devices


def _ok(data=None, msg="ok"):
    return jsonify({"status": "ok", "msg": msg, "data": data or {}})


def _err(msg="error", code=400):
    return jsonify({"status": "error", "msg": msg}), code


def _serial():
    """Pull 'device' param from request (query or JSON body)."""
    if request.method in ("POST", "PUT"):
        body = request.get_json(silent=True) or {}
        return body.get("device") or request.form.get("device", "")
    return request.args.get("device", "")


# ── device management ──────────────────────────────────────────────────────────

@app.get("/api/devices")
def api_devices():
    return _ok(_devices())


@app.post("/api/adb/restart")
def api_adb_restart():
    _run(["adb", "kill-server"])
    _run(["adb", "start-server"])
    return _ok(msg="ADB server restarted")


# ── TCP/IP remote connection ───────────────────────────────────────────────────

@app.post("/api/tcpip/enable")
def api_tcpip_enable():
    """Switch USB-connected device to TCP/IP mode on port 5555."""
    serial = _serial()
    rc, out, err = _adb(serial, "tcpip", "5555")
    if rc != 0:
        return _err(err or "Failed to enable TCP/IP mode")
    # grab device WiFi IP
    rc2, ip_out, _ = _adb(serial, "shell", "ip", "addr", "show", "wlan0")
    ip = ""
    for line in ip_out.splitlines():
        m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", line)
        if m:
            ip = m.group(1)
            break
    return _ok({"ip": ip}, msg=f"TCP/IP mode enabled on port 5555 (device IP: {ip})")


@app.post("/api/tcpip/connect")
def api_tcpip_connect():
    """Connect to a device over TCP/IP."""
    body = request.get_json(silent=True) or {}
    ip   = body.get("ip", "").strip()
    port = body.get("port", "5555")
    if not ip:
        return _err("ip is required")
    target = f"{ip}:{port}"
    rc, out, err = _run(["adb", "connect", target])
    if "connected" in out.lower():
        return _ok({"target": target}, msg=out)
    return _err(out or err or "Connection failed")


@app.post("/api/tcpip/disconnect")
def api_tcpip_disconnect():
    body = request.get_json(silent=True) or {}
    ip   = body.get("ip", "").strip()
    port = body.get("port", "5555")
    target = f"{ip}:{port}" if ip else ""
    args = ["adb", "disconnect"] + ([target] if target else [])
    rc, out, err = _run(args)
    return _ok(msg=out or "Disconnected")


# ── device actions ─────────────────────────────────────────────────────────────

@app.post("/api/reboot")
def api_reboot():
    serial = _serial()
    body   = request.get_json(silent=True) or {}
    mode   = body.get("mode", "system")   # system | recovery | bootloader
    args   = ["reboot"] + ([] if mode == "system" else [mode])
    rc, out, err = _adb(serial, *args)
    if rc != 0:
        return _err(err or "Reboot failed")
    return _ok(msg=f"Rebooting into {mode}")


@app.get("/api/device/info")
def api_device_info():
    serial = _serial()
    props = [
        ("model",            "ro.product.model"),
        ("brand",            "ro.product.vendor.brand"),
        ("device",           "ro.product.vendor.device"),
        ("chipset",          "ro.product.board"),
        ("android_version",  "ro.build.version.release"),
        ("sdk",              "ro.build.version.sdk"),
        ("security_patch",   "ro.build.version.security_patch"),
        ("build_date",       "ro.build.date"),
        ("sim_operator",     "gsm.sim.operator.alpha"),
        ("encryption_state", "ro.crypto.state"),
        ("wifi_interface",   "wifi.interface"),
    ]
    info = {}
    for key, prop in props:
        _, val, _ = _adb(serial, "shell", "getprop", prop)
        info[key] = val.strip()
    return _ok(info)


@app.get("/api/device/root")
def api_device_root():
    serial = _serial()
    rc, out, err = _adb(serial, "shell", "su", "-c", "id")
    is_rooted = "uid=0" in out
    return _ok({"rooted": is_rooted, "output": out or err})


# ── shell ──────────────────────────────────────────────────────────────────────

@app.post("/api/shell")
def api_shell():
    serial = _serial()
    body   = request.get_json(silent=True) or {}
    cmd    = body.get("cmd", "").strip()
    if not cmd:
        return _err("cmd is required")
    # split the command safely; run inside adb shell
    rc, out, err = _adb(serial, "shell", cmd, timeout=60)
    return _ok({"output": out, "stderr": err, "returncode": rc})


# ── packages ───────────────────────────────────────────────────────────────────

@app.get("/api/packages")
def api_packages():
    serial = _serial()
    show   = request.args.get("show", "all")   # all | system | user
    flags  = {"all": [], "system": ["-s"], "user": ["-3"]}
    extra  = flags.get(show, [])
    rc, out, err = _adb(serial, "shell", "pm", "list", "packages", "-f", *extra)
    packages = sorted(
        line.split("=")[-1].strip()
        for line in out.splitlines()
        if line.startswith("package:")
    )
    return _ok({"packages": packages, "count": len(packages)})


@app.post("/api/packages/install")
def api_packages_install():
    serial = _serial()
    if "apk" not in request.files:
        return _err("apk file is required")
    f = request.files["apk"]
    filename = secure_filename(f.filename)
    if not filename.endswith(".apk"):
        return _err("File must be an .apk")
    dest = UPLOADS_DIR / filename
    f.save(str(dest))
    rc, out, err = _adb(serial, "install", "-r", str(dest))
    dest.unlink(missing_ok=True)
    if rc != 0 or "Failure" in out:
        return _err(out or err or "Install failed")
    return _ok(msg=f"Installed {filename} successfully")


@app.post("/api/packages/uninstall")
def api_packages_uninstall():
    serial  = _serial()
    body    = request.get_json(silent=True) or {}
    package = body.get("package", "").strip()
    if not package:
        return _err("package name is required")
    rc, out, err = _adb(serial, "uninstall", package)
    if rc != 0:
        return _err(out or err or "Uninstall failed")
    return _ok(msg=f"Uninstalled {package}")


@app.post("/api/packages/launch")
def api_packages_launch():
    serial  = _serial()
    body    = request.get_json(silent=True) or {}
    package = body.get("package", "").strip()
    if not package:
        return _err("package name is required")
    rc, out, err = _adb(serial, "shell", "monkey", "-p", package, "-c",
                         "android.intent.category.LAUNCHER", "1")
    if rc != 0:
        return _err(out or err or "Launch failed")
    return _ok(msg=f"Launched {package}")


# ── screenshot ─────────────────────────────────────────────────────────────────

@app.get("/api/screenshot")
def api_screenshot():
    serial   = _serial()
    remote   = "/sdcard/kali_pr_screenshot.png"
    local    = SCREENSHOTS_DIR / f"screenshot-{int(time.time())}.png"

    rc, _, err = _adb(serial, "shell", "screencap", "-p", remote)
    if rc != 0:
        return _err(err or "screencap failed")

    rc2, _, err2 = _adb(serial, "pull", remote, str(local))
    _adb(serial, "shell", "rm", "-f", remote)

    if rc2 != 0 or not local.exists():
        return _err(err2 or "pull failed")

    with open(local, "rb") as fh:
        b64 = base64.b64encode(fh.read()).decode()

    return _ok({"image_b64": b64, "filename": local.name})


# ── screen record ──────────────────────────────────────────────────────────────

@app.post("/api/screenrecord/start")
def api_screenrecord_start():
    serial = _serial()
    if serial in _screenrecord_procs:
        return _err("Screen record already running for this device")

    remote = f"/sdcard/kali_pr_rec_{int(time.time())}.mp4"
    _screenrecord_paths[serial] = remote
    proc = subprocess.Popen(
        ["adb"] + (["-s", serial] if serial else []) + ["shell", "screenrecord", remote],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    _screenrecord_procs[serial] = proc
    return _ok({"remote_path": remote}, msg="Screen record started")


@app.post("/api/screenrecord/stop")
def api_screenrecord_stop():
    serial = _serial()
    proc   = _screenrecord_procs.pop(serial, None)
    remote = _screenrecord_paths.pop(serial, None)

    if proc:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    if not remote:
        return _err("No active screen record found for this device")

    time.sleep(1)  # let the device finish writing the file
    fname = f"screenrecord-{int(time.time())}.mp4"
    local = SCREENRECORDS_DIR / fname
    rc, _, err = _adb(serial, "pull", remote, str(local))
    _adb(serial, "shell", "rm", "-f", remote)

    if rc != 0 or not local.exists():
        return _err(err or "Failed to pull recording")

    return _ok({"filename": fname, "url": f"/static/screenrecords/{fname}"}, msg="Recording saved")


# ── file transfer ──────────────────────────────────────────────────────────────

@app.post("/api/files/push")
def api_files_push():
    serial   = _serial()
    if "file" not in request.files:
        return _err("file is required")
    dest_path = (request.form.get("dest") or "/sdcard/").strip()
    f = request.files["file"]
    filename = secure_filename(f.filename)
    local = UPLOADS_DIR / filename
    f.save(str(local))
    rc, out, err = _adb(serial, "push", str(local), dest_path)
    local.unlink(missing_ok=True)
    if rc != 0:
        return _err(err or "Push failed")
    return _ok(msg=f"Pushed {filename} to {dest_path}")


@app.post("/api/files/pull")
def api_files_pull():
    serial    = _serial()
    body      = request.get_json(silent=True) or {}
    src_path  = body.get("src", "").strip()
    if not src_path:
        return _err("src path is required")
    fname = secure_filename(Path(src_path).name) or f"pulled-{int(time.time())}"
    local = PULLS_DIR / fname
    rc, _, err = _adb(serial, "pull", src_path, str(local))
    if rc != 0 or not local.exists():
        return _err(err or "Pull failed")
    return send_file(str(local), as_attachment=True, download_name=fname)


# ── logcat ─────────────────────────────────────────────────────────────────────

@app.get("/api/logcat")
def api_logcat():
    """SSE stream of logcat output."""
    serial = request.args.get("device", "")
    tag    = request.args.get("tag", "")
    level  = request.args.get("level", "V")
    lines  = request.args.get("lines", "200")

    def generate():
        args = ["adb"] + (["-s", serial] if serial else []) + [
            "logcat", "-v", "time", "-T", lines
        ]
        if tag:
            args += [f"{tag}:{level}", "*:S"]

        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, bufsize=1)
        try:
            for line in proc.stdout:
                yield f"data: {line.rstrip()}\n\n"
        finally:
            proc.terminate()

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


# ── SMS ────────────────────────────────────────────────────────────────────────

@app.post("/api/sms/send")
def api_sms_send():
    serial = _serial()
    body   = request.get_json(silent=True) or {}
    number = body.get("number", "").strip()
    msg    = body.get("message", "").strip()
    if not number or not msg:
        return _err("number and message are required")
    # Use am start to open SMS intent — works without root
    intent_cmd = (
        f"am start -a android.intent.action.SENDTO "
        f"-d sms:{number} "
        f"--es sms_body '{msg}' --ez exit_on_sent true"
    )
    rc, out, err = _adb(serial, "shell", intent_cmd)
    if rc != 0:
        return _err(err or "Failed to open SMS intent")
    return _ok(msg=f"SMS intent opened to {number}")


# ── serve frontend ─────────────────────────────────────────────────────────────

@app.get("/")
def index():
    return send_file(str(BASE_DIR / "index.html"))


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="KALI-PR ADB Toolkit server")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=5000, help="Bind port (default: 5000)")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    print(f"[KALI-PR] ADB Toolkit starting on http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=args.debug, threaded=True)
