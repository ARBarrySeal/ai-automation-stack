"""
ondemand_gateway.py - start the Claude relay and the mcpo tool bridge only when needed.

Listens (on this computer only) where Open WebUI and the scripts expect the services:
  127.0.0.1:7777  -> Claude relay   (real process on 127.0.0.1:17777)
  127.0.0.1:8000  -> mcpo bridge    (real process on 127.0.0.1:18000)

The first request to a port starts that service, waits until it answers, then
passes the request through. A service idle for IDLE_MINUTES (default 15) is
stopped again. The gateway itself is small and holds no keys.

Docker Desktop containers reach it via host.docker.internal, as before.

Run:  .venv\\Scripts\\python.exe scripts\\ondemand_gateway.py
"""
import asyncio
import os
import subprocess
import sys
import time

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(SCRIPTS_DIR)
LOG_DIR = os.path.join(REPO_DIR, "output")

# Under pythonw (no console) stdout/stderr are None, which uvicorn's logging
# can't handle: send them to the log file instead.
_SINK = None
if sys.stdout is None or sys.stderr is None:
    os.makedirs(LOG_DIR, exist_ok=True)
    _SINK = open(os.path.join(LOG_DIR, "gateway.log"), "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or _SINK
    sys.stderr = sys.stderr or _SINK
VENV_PY = os.path.join(REPO_DIR, ".venv", "Scripts", "python.exe")
PY = VENV_PY if os.path.exists(VENV_PY) else sys.executable
IDLE_SECONDS = float(os.environ.get("IDLE_MINUTES", "15")) * 60
HOST = "127.0.0.1"
HOP_HEADERS = {"connection", "keep-alive", "transfer-encoding", "upgrade", "host",
               "proxy-connection", "te", "trailer", "content-length"}


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    if sys.stdout is _SINK:
        print(line, flush=True)  # already the log file
        return
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(os.path.join(LOG_DIR, "gateway.log"), "a", encoding="utf-8") as f:
        f.write(line + "\n")
    print(line, flush=True)


class Backend:
    def __init__(self, name, public_port, private_port, ready_path, start_timeout, cmd, cwd, prepare=None):
        self.name, self.public_port, self.private_port = name, public_port, private_port
        self.ready_url = f"http://{HOST}:{private_port}{ready_path}"
        self.start_timeout, self.cmd, self.cwd, self.prepare = start_timeout, cmd, cwd, prepare
        self.proc: subprocess.Popen | None = None
        self.last_used = 0.0
        self.lock = asyncio.Lock()

    async def _ready(self, client: httpx.AsyncClient) -> bool:
        try:
            r = await client.get(self.ready_url, timeout=10)
            return r.status_code < 500
        except httpx.HTTPError:
            return False

    async def ensure(self, client: httpx.AsyncClient) -> bool:
        self.last_used = time.time()
        if self.proc and self.proc.poll() is None and await self._ready(client):
            return True
        async with self.lock:
            if self.proc and self.proc.poll() is None and await self._ready(client):
                return True
            self.stop()
            if self.prepare:
                self.prepare()
            log(f"{self.name}: starting on demand")
            os.makedirs(LOG_DIR, exist_ok=True)
            out = open(os.path.join(LOG_DIR, f"{self.name}.log"), "ab")
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            self.proc = subprocess.Popen(self.cmd, cwd=self.cwd, stdin=subprocess.DEVNULL,
                                         stdout=out, stderr=out, creationflags=flags)
            deadline = time.time() + self.start_timeout
            while time.time() < deadline:
                if self.proc.poll() is not None:
                    log(f"{self.name}: exited during start (see output/{self.name}.log)")
                    return False
                if await self._ready(client):
                    log(f"{self.name}: ready")
                    self.last_used = time.time()
                    return True
                await asyncio.sleep(1)
            log(f"{self.name}: not ready after {self.start_timeout}s")
            return False

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            log(f"{self.name}: stopping")
            if os.name == "nt":  # mcpo/uvx spawn child servers: kill the whole tree
                subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                self.proc.terminate()
        self.proc = None


def render_mcpo_config() -> None:
    subprocess.run([PY, os.path.join(REPO_DIR, "mcpo", "render_config.py")], check=True,
                   stdout=subprocess.DEVNULL)


BACKENDS = [
    Backend("relay", 7777, 17777, "/health", 60,
            [PY, "-m", "uvicorn", "claude_relay:app", "--host", HOST, "--port", "17777", "--log-level", "warning"],
            SCRIPTS_DIR),
    Backend("mcpo", 8000, 18000, "/docs", 180,
            ["uvx", "mcpo", "--host", HOST, "--port", "18000",
             "--config", os.path.join(REPO_DIR, "mcpo", "config.rendered.json")],
            os.path.join(REPO_DIR, "mcpo"), prepare=render_mcpo_config),
]


def make_app(backend: Backend, client: httpx.AsyncClient) -> Starlette:
    async def proxy(request: Request) -> Response:
        if not await backend.ensure(client):
            return Response(f"{backend.name} failed to start; see output/{backend.name}.log", status_code=503)
        url = f"http://{HOST}:{backend.private_port}{request.url.path}"
        if request.url.query:
            url += "?" + request.url.query
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_HEADERS}
        try:
            r = await client.request(request.method, url, headers=headers,
                                     content=await request.body(), timeout=600)
        except httpx.HTTPError as e:
            return Response(f"{backend.name} error: {e}", status_code=502)
        finally:
            backend.last_used = time.time()
        out_headers = {k: v for k, v in r.headers.items()
                       if k.lower() not in HOP_HEADERS and k.lower() != "content-encoding"}
        return Response(r.content, status_code=r.status_code, headers=out_headers)

    methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]
    return Starlette(routes=[Route("/{path:path}", proxy, methods=methods)])


async def idle_reaper() -> None:
    while True:
        await asyncio.sleep(30)
        for b in BACKENDS:
            if b.proc and b.proc.poll() is None and time.time() - b.last_used > IDLE_SECONDS:
                log(f"{b.name}: idle {IDLE_SECONDS / 60:.0f} min")
                b.stop()


async def main() -> None:
    async with httpx.AsyncClient() as client:
        servers = [uvicorn.Server(uvicorn.Config(make_app(b, client), host=HOST, port=b.public_port,
                                                 log_level="warning", lifespan="off"))
                   for b in BACKENDS]
        log("gateway listening: " + ", ".join(f"{b.name} :{b.public_port}" for b in BACKENDS))
        reaper = asyncio.create_task(idle_reaper())
        try:
            await asyncio.gather(*(s.serve() for s in servers))
        finally:
            reaper.cancel()
            for b in BACKENDS:
                b.stop()


if __name__ == "__main__":
    asyncio.run(main())
