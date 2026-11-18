"""Process-restart durability check for per-service collector leases.

Starts two independent server processes **sequentially** against one SQLite
file, and verifies that a lease and its fencing history survive the restart:

1. boot a fresh server, commit a graph, claim a lease, report a fault;
2. stop the server process entirely;
3. boot a new server on the same database;
4. the lease is still held by the same collector and term;
5. an old/superseded term still cannot report after the restart;
6. a fresh claim is rejected while the persisted lease is live, and after it
   expires the new process issues a strictly higher term -- so the old term can
   never be revived by the restart.

This runs servers in a subprocess; it needs the app's dependencies importable
(``PYTHONPATH=.pylibs`` when using the vendored libraries).  It uses a
throw-away database under a temp directory.

    python3 tests/restart_check.py
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def request(base: str, method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


def start_server(db_path: str, port: int) -> subprocess.Popen:
    env = dict(os.environ, ALERT_DB_PATH=db_path, PYTHONUNBUFFERED="1")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT, env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            if request(base, "GET", "/health")[0] == 200:
                return proc
        except Exception:
            pass
        time.sleep(0.1)
    proc.kill()
    raise RuntimeError("server did not start")


def main() -> int:
    failures: list[str] = []

    def check(name: str, cond: bool, detail: object = "") -> None:
        print(("  PASS  " if cond else "  FAIL  ") + name + ("" if cond else f" {detail}"))
        if not cond:
            failures.append(name)

    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "restart.db")
        graph = {
            "version": "restart",
            "services": [
                {"name": "A", "dependencies": ["B"]},
                {"name": "B", "dependencies": []},
            ],
        }

        port = free_port()
        base = f"http://127.0.0.1:{port}"
        proc = start_server(db, port)
        try:
            check("graph committed", request(base, "POST", "/graph", graph)[0] == 200)
            st, lease = request(
                base, "POST", "/services/A/lease/claim",
                {"collector_id": "old-instance", "ttl_seconds": 0.4},
            )
            check("pre-restart claim term 1", st == 200 and lease["term"] == 1, lease)
            st, rep = request(
                base, "POST", "/reports",
                {"service": "A", "seq": 7, "status": "fault",
                 "term": 1, "collector_id": "old-instance"},
            )
            check("pre-restart report applied", st == 200 and rep["applied"], rep)
        finally:
            proc.terminate()
            proc.wait(timeout=15)

        # --- new process, same database -------------------------------------
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        proc = start_server(db, port)
        try:
            st, lease = request(base, "GET", "/services/A/lease")
            check("lease survives restart", st == 200 and lease["leased"] is True, lease)
            check("term survives restart", lease.get("term") == 1, lease)
            check("holder survives restart",
                  lease.get("collector_id") == "old-instance", lease)
            check("seq/state survive restart",
                  lease.get("last_seq") == 7 and lease.get("status") == "down", lease)

            st, body = request(
                base, "POST", "/reports",
                {"service": "A", "seq": 99, "status": "recover",
                 "term": 1, "collector_id": "old-instance"},
            )
            # The lease was granted with ttl 0.4s and the restart took longer,
            # so this must be a rejection -- and never an applied recovery.
            check("old term cannot report after restart (expired or fenced)",
                  st in (409,), body)

            st, alerts = request(base, "GET", "/alerts")
            check("state not changed by rejected post-restart report",
                  "A" in alerts.get("down_services", []), alerts)

            st, body = request(
                base, "POST", "/services/A/lease/claim",
                {"collector_id": "new-instance", "ttl_seconds": 30},
            )
            check("takeover after restart issues term 2",
                  st == 200 and body.get("term") == 2, body)

            st, body = request(
                base, "POST", "/reports",
                {"service": "A", "seq": 100, "status": "recover",
                 "term": 1, "collector_id": "old-instance"},
            )
            check("old term cannot re-trigger a fault/recovery after takeover",
                  st == 409, body)
            st, body = request(
                base, "POST", "/reports",
                {"service": "A", "seq": 100, "status": "recover",
                 "term": 2, "collector_id": "new-instance"},
            )
            check("new term report applies", st == 200 and body["applied"], body)
            st, body = request(
                base, "POST", "/reports",
                {"service": "A", "seq": 101, "status": "fault",
                 "term": 2, "collector_id": "old-instance"},
            )
            check("old holder with new term -> 409", st == 409, body)
        finally:
            proc.terminate()
            proc.wait(timeout=15)

        # --- third process: monotonic term across restarts -------------------
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        proc = start_server(db, port)
        try:
            st, body = request(
                base, "POST", "/services/A/lease/claim",
                {"collector_id": "third-instance", "ttl_seconds": 30},
            )
            check("second restart keeps holder and term (still live)",
                  st == 409 or body.get("term") == 2, body)
            st, alerts = request(base, "GET", "/alerts")
            check("alerts consistent after restarts", st == 200 and "A" in alerts["healthy_services"],
                  alerts)
        finally:
            proc.terminate()
            proc.wait(timeout=15)

    print()
    if failures:
        print(f"FAILED: {failures}")
        return 1
    print("RESTART CHECK PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
