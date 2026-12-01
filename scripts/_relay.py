"""
_relay.py - make sure the Claude relay (port 7777) is reachable.

Call ensure_relay() before talking to the relay. If port 7777 answers this is a
quick health check. Otherwise it launches the on-demand gateway
(ondemand_gateway.py, logs to output/gateway.log), which starts the relay itself
on the first request and stops it again when idle. Waits up to ~60s.
"""
import os
import subprocess
import sys
import time

import requests

RELAY_HEALTH = "http://127.0.0.1:7777/health"
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(SCRIPTS_DIR)


def _up(timeout: float = 30) -> bool:
    try:
        # /health pings Ollama (~2s) and may include the relay's own start-up.
        return requests.get(RELAY_HEALTH, timeout=timeout).status_code < 500
    except requests.exceptions.RequestException:
        return False


def start_gateway() -> None:
    venv_py = os.path.join(REPO_DIR, ".venv", "Scripts", "pythonw.exe")
    py = venv_py if os.path.exists(venv_py) else sys.executable
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    # The gateway writes its own output/gateway.log; keep no handles to it.
    subprocess.Popen(
        [py, os.path.join(SCRIPTS_DIR, "ondemand_gateway.py")],
        cwd=SCRIPTS_DIR, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True,
    )


def ensure_relay(wait_seconds: float = 60.0) -> bool:
    """Return True once the relay answers, starting the gateway first if needed."""
    if _up(timeout=3) or _up():
        return True
    print("[relay] not reachable - starting the on-demand gateway...", file=sys.stderr)
    start_gateway()
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        time.sleep(1)
        if _up():
            return True
    print("[relay] did not come up - see output/gateway.log and output/relay.log", file=sys.stderr)
    return False
