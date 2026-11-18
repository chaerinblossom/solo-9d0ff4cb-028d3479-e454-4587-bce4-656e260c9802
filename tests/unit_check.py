"""In-process checks for lease atomicity and edge cases.

Complements ``tests/selftest.py`` (black-box HTTP).  This one drives the
service layer directly against a throw-away SQLite file so it can inject real
write failures and inspect tables after the fact:

* a failed lease write leaves **no** lease row behind;
* a failed report write leaves state, seq and the event log untouched;
* superseded/expired terms cannot be revived by a clock that moves backwards;
* graph replacement keeps same-named leases (including services dropped and
  re-added).

Run:  PYTHONPATH=.pylibs python3 tests/unit_check.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import time

TMP = tempfile.mkdtemp(prefix="lease-unit-")
os.environ["ALERT_DB_PATH"] = os.path.join(TMP, "unit.db")

from app import lease_service  # noqa: E402
from app.database import get_connection, init_db, read_tx  # noqa: E402
from app.errors import (  # noqa: E402
    LeaseExpired,
    LeaseHeld,
    LeaseInvalid,
    LeaseRequired,
)
from app.graph_service import replace_graph  # noqa: E402
from app.lease_service import claim_lease, lease_status, renew_lease  # noqa: E402
from app.report_service import submit_report  # noqa: E402
from app.schemas import (  # noqa: E402
    GraphPayload,
    LeaseClaimPayload,
    LeaseRenewPayload,
    ReportPayload,
    ServiceIn,
)

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: object = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        FAILURES.append(name)
        print(f"  FAIL  {name} {detail}")


def graph(*names: str) -> GraphPayload:
    return GraphPayload(
        version="unit",
        services=[ServiceIn(name=n, dependencies=[]) for n in names],
    )


def report(service: str, seq: int, status: str = "fault", term=None, collector=None):
    return submit_report(
        ReportPayload(
            service=service, seq=seq, status=status, term=term, collector_id=collector
        )
    )


def counts() -> tuple[int, int]:
    with read_tx() as conn:
        leases = conn.execute("SELECT COUNT(*) AS n FROM service_leases").fetchone()["n"]
        events = conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
    return leases, events


def main() -> int:
    init_db()
    replace_graph(graph("A", "B", "C"))

    print("[U1] unleased services keep the original report path")
    r = report("A", 1)
    check("unleased report applies", r["applied"] is True and r["last_seq"] == 1, r)

    print("[U2] first claim returns term/expiry/seq and fences reports")
    lease = claim_lease("A", LeaseClaimPayload(collector_id="old", ttl_seconds=30))
    check("term 1", lease["term"] == 1, lease)
    check("returns current seq", lease["last_seq"] == 1, lease)
    check("returns current state", lease["status"] == "down", lease)
    check("returns expiry", lease["expires_at_ms"] > lease["server_now_ms"], lease)

    try:
        report("A", 2)
        check("leased report without term rejected", False)
    except LeaseRequired:
        check("leased report without term rejected", True)

    r = report("A", 2, term=1, collector="old")
    check("report with live term applies", r["applied"] is True, r)

    print("[U3] old term, high seq cannot change state/seq/event log")
    seq_before = lease_status("A")["last_seq"]
    events_before = counts()[1]
    for kwargs in (
        {"term": 99},
        {"term": 1, "collector": "impostor"},
    ):
        try:
            report("A", 999, "recover", **kwargs)
            check(f"rejected {kwargs}", False)
        except (LeaseInvalid,):
            check(f"rejected {kwargs}", True)
    check("seq unchanged", lease_status("A")["last_seq"] == seq_before, lease_status("A"))
    check("state unchanged", lease_status("A")["status"] == "down", lease_status("A"))
    check("rejected reports add no event rows", counts()[1] == events_before, counts())

    print("[U4] failed lease write leaves no half lease")
    fake_now = [int(time.time() * 1000)]

    def broken_advance(conn, now_ms):  # noqa: ARG001
        raise RuntimeError("simulated disk failure")

    real_advance = lease_service._advance_clock
    lease_service._advance_clock = broken_advance
    try:
        claim_lease("B", LeaseClaimPayload(collector_id="crashy", ttl_seconds=30))
        check("failing claim raises", False)
    except RuntimeError:
        check("failing claim raises", True)
    finally:
        lease_service._advance_clock = real_advance

    with read_tx() as conn:
        row = conn.execute(
            "SELECT * FROM service_leases WHERE service = 'B'"
        ).fetchone()
    check("no lease row after failed claim", row is None, dict(row) if row else None)
    check("service B still unleased", lease_status("B")["leased"] is False)

    print("[U5] failed report write leaves no half report")
    before = lease_status("A")
    with get_connection() as conn:
        conn.execute(
            "CREATE TRIGGER fail_events BEFORE INSERT ON events "
            "BEGIN SELECT RAISE(ABORT, 'simulated event write failure'); END"
        )
    try:
        try:
            report("A", 50, "recover", term=1, collector="old")
            check("failing report raises", False)
        except Exception as exc:  # sqlite3.IntegrityError / OperationalError
            check("failing report raises", "simulated" in str(exc), exc)
    finally:
        with get_connection() as conn:
            conn.execute("DROP TRIGGER IF EXISTS fail_events")
    after = lease_status("A")
    check(
        "state/seq untouched after failed report",
        (after["last_seq"], after["status"]) == (before["last_seq"], before["status"]),
        (before, after),
    )
    check("failed report leaves no event row", counts()[1] == events_before, counts())

    print("[U6] expired term stays invalid even if the clock rolls back")
    claim = claim_lease("C", LeaseClaimPayload(collector_id="c-old", ttl_seconds=0.05))
    real_now_ms = lease_service._now_ms
    base = claim["server_now_ms"]
    try:
        # Move the clock forward past expiry and confirm the fence rejects.
        lease_service._now_ms = lambda: base + 1_000
        try:
            report("C", 1, term=claim["term"], collector="c-old")
            check("expired term rejected", False)
        except LeaseExpired:
            check("expired term rejected", True)

        # A restart/clock rollback must not revive it: takeover issues term+1.
        lease_service._now_ms = lambda: base + 10
        try:
            report("C", 1, term=claim["term"], collector="c-old")
            check("clock rollback cannot revive expired term", False)
        except (LeaseExpired, LeaseInvalid):
            check("clock rollback cannot revive expired term", True)

        new = claim_lease("C", LeaseClaimPayload(collector_id="c-new", ttl_seconds=30))
        check("takeover after expiry increments term", new["term"] == claim["term"] + 1, new)
        try:
            report("C", 1, term=claim["term"], collector="c-old")
            check("old term fenced after takeover", False)
        except (LeaseInvalid, LeaseExpired):
            check("old term fenced after takeover", True)
    finally:
        lease_service._now_ms = real_now_ms

    print("[U7] graph replacement preserves leases, including re-added services")
    replace_graph(graph("A", "B", "C"))
    st = lease_status("A")
    check("same-name lease kept across swap", st["leased"] and st["term"] == lease["term"], st)
    replace_graph(graph("A", "B"))  # C dropped
    replace_graph(graph("A", "B", "C"))  # C re-added
    st = lease_status("C")
    check("re-added service keeps its lease/term", st["leased"] and st["term"] == new["term"], st)

    print("[U8] renew extends without bumping; wrong holder cannot renew")
    before = lease_status("A")
    renewed = renew_lease(
        "A", LeaseRenewPayload(collector_id="old", term=before["term"], ttl_seconds=60)
    )
    check("renew keeps term", renewed["term"] == before["term"], renewed)
    check("renew extends expiry", renewed["expires_at_ms"] > before["expires_at_ms"], renewed)
    try:
        renew_lease(
            "A", LeaseRenewPayload(collector_id="other", term=before["term"], ttl_seconds=60)
        )
        check("non-holder renew rejected", False)
    except LeaseInvalid:
        check("non-holder renew rejected", True)
    try:
        claim_lease("A", LeaseClaimPayload(collector_id="other", ttl_seconds=30))
        check("live takeover rejected", False)
    except LeaseHeld:
        check("live takeover rejected", True)

    print(f"\n{'-' * 60}\nPASS={PASS} FAIL={FAIL}")
    if FAIL:
        print("Failures:", FAILURES)
        return 1
    print("ALL UNIT CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
