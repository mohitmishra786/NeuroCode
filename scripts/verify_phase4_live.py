#!/usr/bin/env python3
"""Phase 4 live-wiring verification (one-off, run manually).

Starts a disposable Neo4j + the real uvicorn app, indexes a throwaway copy
of examples/demo_pkg, then drives file modification/addition/deletion/rename
through the OS and asserts the WebSocket broadcasts committed revisions.
Finally restarts the server to verify watchers resume from the database.
"""

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
import websockets

PORT = 47690
NEO4J_PORT = 47691
CONTAINER = "neurocode-phase4-verify"
BASE = f"http://127.0.0.1:{PORT}"
WS = f"ws://127.0.0.1:{PORT}/ws"

BACKEND = Path(__file__).resolve().parent.parent / "backend"


def sh(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


async def wait_health(client: httpx.AsyncClient, timeout: float = 120) -> None:
    """Wait until the API is up AND its Neo4j connection is live."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            r = await client.get(f"{BASE}/health")
            if r.status_code == 200 and r.json().get("neo4j") == "connected":
                return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(1.0)
    raise RuntimeError("server did not become healthy with a live Neo4j")


async def receive_until(ws, wanted_type: str, timeout: float = 30) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=max(0.5, deadline - time.monotonic()))
            msg = json.loads(raw)
            if msg.get("type") == wanted_type:
                return msg
        except TimeoutError:
            continue
    raise RuntimeError(f"no {wanted_type} message within {timeout}s")


async def main() -> int:
    work = Path("/tmp/neurocode-phase4") / "demo_pkg"
    if work.exists():
        shutil.rmtree(work)
    work.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(BACKEND.parent / "examples" / "demo_pkg", work)

    sh(["docker", "rm", "-f", CONTAINER])
    r = sh([
        "docker", "run", "-d", "--rm", "--name", CONTAINER,
        "-p", f"127.0.0.1:{NEO4J_PORT}:7687",
        "-e", "NEO4J_AUTH=neo4j/verify123",
        "neo4j:5.26-community",
    ])
    if r.returncode != 0:
        print("docker failed:", r.stderr)
        return 1

    # Wait for Bolt to accept TCP connections before starting the app.
    import socket
    deadline = time.monotonic() + 120
    bolt_ready = False
    while time.monotonic() < deadline and not bolt_ready:
        try:
            with socket.create_connection(("127.0.0.1", NEO4J_PORT), timeout=2):
                bolt_ready = True
        except OSError:
            time.sleep(2.0)
    if not bolt_ready:
        print("neo4j container did not open the bolt port")
        return 1
    # Give the database a moment to finish its internal startup.
    time.sleep(8.0)

    env = dict(
        os.environ,
        NEO4J_URI=f"bolt://127.0.0.1:{NEO4J_PORT}",
        NEO4J_USER="neo4j",
        NEO4J_PASSWORD="verify123",
        NEO4J_DATABASE="neo4j",
        ENVIRONMENT="development",
        API_ALLOWED_PARSE_PATHS=str(work.parent),
        WATCHER_DEBOUNCE_DELAY_MS="300",
    )

    server = subprocess.Popen(
        [str(BACKEND / ".venv/bin/uvicorn"), "api.main:app",
         "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=str(BACKEND), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    logs: list[str] = []
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            await wait_health(client)
            print("server healthy")

            parse = await client.post(
                f"{BASE}/graph/parse",
                json={"path": str(work), "project": "phase4"},
            )
            parse.raise_for_status()
            print("parsed:", parse.json()["modules_parsed"], "modules")

            async with websockets.connect(WS) as ws:
                hello = json.loads(await ws.recv())
                assert hello["type"] == "connected", hello
                print("ws connected; projects:", hello["projects"])
                assert any(p["id"] == "phase4" for p in hello["projects"])

                # --- modify ---
                (work / "demo_pkg" / "models.py").write_text(
                    (work / "demo_pkg" / "models.py").read_text()
                    + "\n\ndef fresh_function() -> int:\n    return 42\n"
                )
                msg = await receive_until(ws, "graph_updated")
                print("modify ->", {k: msg[k] for k in ("revision", "affected_modules", "added_count")})
                assert msg["revision"] == 2
                assert any(a.endswith("demo_pkg/models.py") for a in msg["affected_modules"])

                # --- add ---
                (work / "demo_pkg" / "newmod.py").write_text("def brand_new() -> str:\n    return 'n'\n")
                msg = await receive_until(ws, "graph_updated")
                print("add    ->", {k: msg[k] for k in ("revision", "added_count")})
                assert msg["revision"] == 3

                # --- delete ---
                (work / "demo_pkg" / "newmod.py").unlink()
                msg = await receive_until(ws, "graph_updated")
                print("delete ->", {k: msg[k] for k in ("revision", "removed_count")})
                assert msg["revision"] == 4

                # --- rename ---
                (work / "demo_pkg" / "utils" / "formatting.py").rename(
                    work / "demo_pkg" / "utils" / "formatting_renamed.py"
                )
                msg = await receive_until(ws, "graph_updated")
                print("rename ->", {k: msg[k] for k in ("revision", "affected_modules")})
                assert msg["revision"] == 5
                renamed = [a for a in msg["affected_modules"] if "formatting_renamed" in a]
                assert renamed, msg["affected_modules"]

            # --- restart the server; watchers must resume from the DB ---
            server.send_signal(signal.SIGINT)
            server.wait(timeout=15)
            print("server stopped; restarting")
            server2 = subprocess.Popen(
                [str(BACKEND / ".venv/bin/uvicorn"), "api.main:app",
                 "--host", "127.0.0.1", "--port", str(PORT)],
                cwd=str(BACKEND), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            try:
                await wait_health(client)
                (work / "demo_pkg" / "models.py").write_text(
                    "class PostRestart:\n    def ping(self) -> bool:\n        return True\n"
                )
                async with websockets.connect(WS) as ws:
                    await ws.recv()  # connected
                    msg = await receive_until(ws, "graph_updated", timeout=30)
                    print("post-restart modify ->",
                          {k: msg[k] for k in ("revision", "affected_modules")})
                    assert msg["revision"] == 6, msg
                print("watcher resumed after restart: OK")
            finally:
                server2.send_signal(signal.SIGINT)
                try:
                    server2.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    server2.kill()

        print("\nPHASE 4 LIVE VERIFICATION: ALL CHECKS PASSED")
        return 0
    except Exception as e:
        print("\nVERIFICATION FAILED:", e)
        return 1
    finally:
        if server.poll() is None:
            server.send_signal(signal.SIGINT)
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
        sh(["docker", "rm", "-f", CONTAINER])


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
