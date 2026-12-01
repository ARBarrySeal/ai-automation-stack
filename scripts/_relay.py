"""
_relay.py - start the Claude relay (port 7777) on demand.

Call ensure_relay() before talking to the relay. If it is already up this is a
quick health check; otherwise it launches the relay in the background (logs to
output/relay.log) and waits up to ~60s for it to answer.
"""
import os
import subprocess
import sys
import time

import requests

RELAY_HEALTH = "http://127.0.0.1:7777/health"
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(SCRIPTS_DIR)


def _up() -> bool:
    try:
        # /health also pings Ollama, which takes ~2s, so allow a generous timeout.
        return requests.get(RELAY_HEALTH, timeout=10).status_code < 500
    except requests.exceptions.RequestException:
        return False


def ensure_relay(wait_seconds: float = 60.0) -> bool:
    """Return True once the relay answers, starting it first if needed."""
    if _up():
        return True
    venv_py = os.path.join(REPO_DIR, ".venv", "Scripts", "python.exe")
    py = venv_py if os.path.exists(venv_py) else sys.executable
    log_dir = os.path.join(REPO_DIR, "output")
    os.makedirs(log_dir, exist_ok=True)
    log = open(os.path.join(log_dir, "relay.log"), "ab")
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    print("[relay] not running - starting it on port 7777...", file=sys.stderr)
    subprocess.Popen(
        # The relay has no auth: bind to this computer only unless RELAY_HOST says otherwise.
        # (Docker Desktop containers still reach it via host.docker.internal.)
        [py, "-m", "uvicorn", "claude_relay:app", "--host", os.environ.get("RELAY_HOST", "127.0.0.1"),
         "--port", "7777", "--log-level", "warning"],
        cwd=SCRIPTS_DIR,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        creationflags=flags,
        close_fds=True,
    )
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if _up():
            return True
        time.sleep(0.5)
    print("[relay] did not come up - see output/relay.log", file=sys.stderr)
    return False
