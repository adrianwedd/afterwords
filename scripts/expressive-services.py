#!/usr/bin/env python3
"""Manage Afterwords' on-demand expressive research services.

The production server on port 7860 is deliberately out of scope.  Local
research needs the lightweight sidecar supervisor and the isolated API.  The
M5 reverse tunnel is an explicit additional consumer and is never started
merely because local expressive synthesis is requested.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import Request, urlopen


LOCAL = ("sidecar", "api")
ALL = ("m5", "api", "sidecar")
URLS = {
    "sidecar": "http://127.0.0.1:7861/health",
    "api": "http://127.0.0.1:7862/health",
}


def label(name: str) -> str:
    return f"net.afterwords.expressive.{name}"


def launch_agents() -> Path:
    override = os.environ.get("AFTERWORDS_LAUNCH_AGENTS")
    return Path(override) if override else Path.home() / "Library/LaunchAgents"


def domain() -> str:
    return os.environ.get("AFTERWORDS_LAUNCHD_DOMAIN", f"gui/{os.getuid()}")


def launchctl(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    command = [os.environ.get("AFTERWORDS_LAUNCHCTL", "/bin/launchctl"), *args]
    return subprocess.run(command, check=check, text=True, capture_output=True)


def loaded(name: str) -> bool:
    return launchctl("print", f"{domain()}/{label(name)}", check=False).returncode == 0


def plist_path(name: str) -> Path:
    return launch_agents() / f"{label(name)}.plist"


def validate_plist(name: str) -> Path:
    path = plist_path(name)
    try:
        data = plistlib.loads(path.read_bytes())
    except (OSError, plistlib.InvalidFileException) as exc:
        raise RuntimeError(f"expressive service definition unavailable: {path}: {exc}") from exc
    if data.get("Label") != label(name):
        raise RuntimeError(f"expressive service label mismatch: {path}")
    if data.get("RunAtLoad") is not False or data.get("KeepAlive") is not False:
        raise RuntimeError(f"refusing persistent expressive service definition: {path}")
    return path


def health(name: str, timeout: float = 1.0) -> dict | None:
    url = URLS.get(name)
    if not url:
        return None
    try:
        with urlopen(url, timeout=timeout) as response:
            value = json.load(response)
        return value if isinstance(value, dict) else None
    except (OSError, URLError, ValueError, json.JSONDecodeError):
        return None


def wait_healthy(name: str, seconds: float) -> dict:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = health(name)
        if value:
            return value
        time.sleep(0.25)
    raise RuntimeError(f"{label(name)} did not become healthy within {seconds:g}s")


def start(names: tuple[str, ...]) -> None:
    started_here: list[str] = []
    try:
        for name in names:
            path = validate_plist(name)
            was_loaded = loaded(name)
            if not was_loaded:
                launchctl("bootstrap", domain(), str(path))
                started_here.append(name)
            launchctl("kickstart", "-k", f"{domain()}/{label(name)}")
            if name in URLS:
                value = wait_healthy(name, 90 if name == "api" else 15)
                print(f"started {label(name)} health={value.get('status') or value.get('service') or 'ok'}")
            else:
                print(f"started {label(name)} (remote availability is reported in its log)")
    except BaseException:
        # A half-started research fleet is more surprising than a failed start.
        # Roll back only jobs this invocation bootstrapped; never stop a service
        # that was already owned by another active research session.
        for name in reversed(started_here):
            launchctl("bootout", f"{domain()}/{label(name)}", check=False)
        raise


def stop(names: tuple[str, ...]) -> None:
    for name in names:
        if loaded(name):
            result = launchctl("bootout", f"{domain()}/{label(name)}", check=False)
            if result.returncode:
                detail = (result.stderr or result.stdout).strip()
                raise RuntimeError(f"could not stop {label(name)}: {detail}")
            print(f"stopped {label(name)}")
        else:
            print(f"stopped {label(name)} (already inactive)")


def status() -> int:
    active = False
    for name in ("sidecar", "api", "m5"):
        is_loaded = loaded(name)
        value = health(name) if is_loaded else None
        state = "running" if value else ("loaded" if is_loaded else "stopped")
        detail = ""
        if value is not None:
            if name == "sidecar":
                detail = f" pending={value.get('pending')} worker_alive={value.get('worker_alive')}"
            elif name == "api":
                detail = f" voices={len(value.get('voices', []))}"
        print(f"{name}: {state}{detail}")
        active = active or is_loaded
    return 0 if active else 3


def release() -> None:
    if not health("sidecar"):
        print("sidecar is stopped; no expressive model is resident")
        return
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from expressive.auth import authorization_headers

    request = Request("http://127.0.0.1:7861/release", data=b"", method="POST",
                      headers=authorization_headers())
    with urlopen(request, timeout=10) as response:
        value = json.load(response)
    if value != {"released": True}:
        raise RuntimeError(f"unexpected release response: {value!r}")
    print("released idle expressive model worker")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    start_parser = sub.add_parser("start", help="start local expressive API and sidecar")
    start_parser.add_argument("--with-m5", action="store_true",
                              help="also start the M5 reverse tunnel")
    stop_parser = sub.add_parser("stop", help="stop expressive jobs; production is untouched")
    stop_parser.add_argument("--local-only", action="store_true",
                             help="leave an explicitly started M5 tunnel running")
    sub.add_parser("status", help="show expressive job and health state")
    sub.add_parser("release", help="unload the idle model worker but keep local services")
    args = parser.parse_args()
    try:
        if args.command == "start":
            start(LOCAL)
            if args.with_m5:
                start(("m5",))
        elif args.command == "stop":
            stop(("api", "sidecar") if args.local_only else ALL)
        elif args.command == "status":
            return status()
        elif args.command == "release":
            release()
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"afterwords expressive: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
