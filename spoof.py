#!/usr/bin/env python3
"""iOS GPS spoofer via pymobiledevice3 tunneld + DVT simulate-location."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from getpass import getpass

TUNNELD_URL = "http://127.0.0.1:49151/"
PYMOBILEDEVICE3 = os.environ.get("PYMOBILEDEVICE3", "pymobiledevice3")


def run(cmd: list[str], check: bool = False, timeout: float | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=check, timeout=timeout)


def which_pymobiledevice3() -> str:
    path = run(["which", PYMOBILEDEVICE3]).stdout.strip()
    if not path:
        print(f"[!] `{PYMOBILEDEVICE3}` not found. Install with: pipx install pymobiledevice3")
        sys.exit(1)
    return path


def ensure_sudo() -> str | None:
    if os.geteuid() == 0:
        return None
    print("[*] Administrator privileges required for the iOS tunnel.")
    password = getpass("Enter Mac sudo password: ")
    test = subprocess.run(
        ["sudo", "-S", "-v"],
        input=password + "\n",
        capture_output=True,
        text=True,
    )
    if test.returncode != 0:
        print("[!] Incorrect password. Aborting.")
        sys.exit(1)
    return password


def sudo_popen(cmd_args: list[str], sudo_pass: str | None) -> subprocess.Popen:
    if sudo_pass:
        proc = subprocess.Popen(
            ["sudo", "-S", *cmd_args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdin is not None
        proc.stdin.write(sudo_pass + "\n")
        proc.stdin.flush()
        return proc
    return subprocess.Popen(
        ["sudo", *cmd_args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )


def fetch_tunneld_devices() -> dict:
    try:
        with urllib.request.urlopen(TUNNELD_URL, timeout=2) as resp:
            return json.load(resp)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        return {}


def pick_device(devices: dict) -> tuple[str, str, int] | None:
    """Return (udid, rsd_host, rsd_port) from tunneld JSON."""
    for udid, tunnels in devices.items():
        if not tunnels:
            continue
        t0 = tunnels[0]
        host = t0.get("tunnel-address")
        port = t0.get("tunnel-port")
        if host and port:
            return udid, host, int(port)
    return None


def wait_for_tunnel(timeout: float = 25.0) -> tuple[str, str, int]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        picked = pick_device(fetch_tunneld_devices())
        if picked:
            return picked
        time.sleep(0.4)
    print("[!] Tunnel is running but no device appeared.")
    print("    Unlock iPhone, keep USB connected, tap Trust if prompted.")
    sys.exit(1)


def ensure_mounted(udid: str) -> None:
    print("[*] Ensuring Developer Disk Image is mounted...")
    res = run(
        [PYMOBILEDEVICE3, "mounter", "auto-mount", "--tunnel", udid],
        timeout=60,
    )
    out = (res.stdout + res.stderr).strip()
    if out:
        # Keep it short — only show last meaningful line
        last = [ln for ln in out.splitlines() if ln.strip()][-1]
        print(f"    {last}")


def start_simulation(udid: str, lat: str, lon: str) -> subprocess.Popen:
    """DVT set keeps the connection open until SIGINT — that holds the spoof."""
    return subprocess.Popen(
        [
            PYMOBILEDEVICE3,
            "developer",
            "dvt",
            "simulate-location",
            "set",
            "--tunnel",
            udid,
            "--",
            lat,
            lon,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )


def confirm_set_started(proc: subprocess.Popen, timeout: float = 15.0) -> bool:
    """Wait until pymobiledevice3 prints the hold message or the process dies."""
    assert proc.stdout is not None
    deadline = time.time() + timeout
    buffered = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            rest = proc.stdout.read() or ""
            buffered += rest
            print("[!] simulate-location exited early:")
            print(buffered.strip() or "(no output)")
            return False

        # Non-blocking-ish read: readline can block; use short select via timeout on poll loop
        line = ""
        # Prefer reading available lines without indefinite block
        import select

        ready, _, _ = select.select([proc.stdout], [], [], 0.5)
        if ready:
            line = proc.stdout.readline()
            buffered += line
            if "Ctrl+C" in line or "SIGINT" in line or "SIGTERM" in line:
                return True
    # Still alive after timeout — usually means set is holding even without the banner
    if proc.poll() is None:
        return True
    print("[!] Timed out waiting for simulate-location.")
    print(buffered.strip() or "(no output)")
    return False


def clear_location(udid: str) -> None:
    run(
        [
            PYMOBILEDEVICE3,
            "developer",
            "dvt",
            "simulate-location",
            "clear",
            "--tunnel",
            udid,
        ],
        timeout=30,
    )


def main() -> None:
    which_pymobiledevice3()
    print("=" * 50)
    print("       iOS GPS Spoofer (All-In-One)")
    print("=" * 50)

    sudo_pass = ensure_sudo()
    tunnel_proc: subprocess.Popen | None = None
    sim_proc: subprocess.Popen | None = None
    udid = ""

    # Attach to existing tunneld, or start one
    existing = fetch_tunneld_devices()
    if existing:
        print("[+] Found existing tunneld.")
    else:
        print("[*] Launching pymobiledevice3 tunneld (sudo)...")
        tunnel_proc = sudo_popen([PYMOBILEDEVICE3, "remote", "tunneld"], sudo_pass)

    udid, rsd_host, rsd_port = wait_for_tunnel()
    print(f"[+] Device {udid}")
    print(f"[+] Live tunnel --rsd {rsd_host} {rsd_port}")

    ensure_mounted(udid)

    def stop_sim() -> None:
        nonlocal sim_proc
        if sim_proc and sim_proc.poll() is None:
            sim_proc.send_signal(signal.SIGINT)
            try:
                sim_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                sim_proc.kill()
        sim_proc = None

    def cleanup(*_args) -> None:
        print("\n[*] Stopping simulation and cleaning up...")
        stop_sim()
        try:
            clear_location(udid)
        except Exception:
            pass
        if tunnel_proc and tunnel_proc.poll() is None:
            tunnel_proc.terminate()
            try:
                tunnel_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                tunnel_proc.kill()
        print("[+] Reverted to real GPS. Done.")
        sys.exit(0)

    signal.signal(signal.SIGINT, cleanup)
    signal.signal(signal.SIGTERM, cleanup)

    print("\nKeep this process running while you want the fake location.")
    print("Open Maps / Find My on the phone to verify.\n")

    try:
        while True:
            print("-" * 50)
            user_input = input("Enter coords (lat, lon) or 'clear' (Ctrl+C to quit): ").strip()
            if not user_input:
                continue

            if user_input.lower() in ("clear", "reset"):
                stop_sim()
                clear_location(udid)
                print("[+] GPS simulation cleared.")
                continue

            parts = [p for p in re.split(r"[,\s]+", user_input) if p]
            if len(parts) != 2:
                print("[!] Invalid format. Example: 40.806075, -96.609455")
                continue

            lat, lon = parts
            try:
                float(lat)
                float(lon)
            except ValueError:
                print("[!] Latitude/longitude must be numbers.")
                continue

            # Refresh tunnel in case USB renegotiated
            picked = pick_device(fetch_tunneld_devices())
            if not picked:
                print("[!] Lost tunnel. Is the phone unlocked and plugged in?")
                continue
            udid, rsd_host, rsd_port = picked

            stop_sim()
            print(f"[*] Setting location to {lat}, {lon} via {rsd_host}:{rsd_port} ...")
            sim_proc = start_simulation(udid, lat, lon)
            if confirm_set_started(sim_proc):
                print(f"[✓] Holding spoof at ({lat}, {lon})")
                print("    Leave this running. Check Apple Maps / Find My now.")
            else:
                stop_sim()
                print("[!] Failed to set location.")
    except (KeyboardInterrupt, SystemExit):
        cleanup()


if __name__ == "__main__":
    main()
