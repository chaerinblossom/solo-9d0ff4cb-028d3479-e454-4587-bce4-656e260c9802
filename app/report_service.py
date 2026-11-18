"""Fault/recovery report processing with per-service monotonic sequence numbers."""
from __future__ import annotations

from .database import write_tx
from .errors import ReportConflict, UnknownService
from .lease_service import check_lease_for_report, read_lease_clock
from .schemas import ReportPayload

# Report status -> stored state.
_STATUS_MAP = {"fault": "down", "recover": "up"}


def submit_report(payload: ReportPayload) -> dict:
    """Process one fault/recovery report.

    Sequence semantics (per service, strictly increasing positive integers):

    * ``seq > last_seq``           -> apply the new state.
    * ``seq == last_seq``, same    -> idempotent retry, no state change.
    * ``seq == last_seq``, differ  -> 409 conflict, no state change.
    * ``seq <  last_seq``          -> stale/late report, 409, never rolls back.

    The service must exist in the currently committed graph.

    Fencing semantics: once a service has been leased, the report must carry
    the current, unexpired term (and, if a collector identity is supplied, be
    the holder).  The lease check runs first inside the write transaction, so a
    rejected term leaves state, sequence numbers, the event log and therefore
    ``/alerts`` untouched -- even if the sender supplies an arbitrarily high
    ``seq``.

    Domain rejections are raised only *after* the transaction commits.  No
    state is written for them, but the lease-clock observation is persisted,
    which is what prevents a clock rollback from reviving an expired term.
    """
    wanted = _STATUS_MAP[payload.status]
    rejection: Exception | None = None
    result: dict | None = None

    with write_tx() as conn:
        exists = conn.execute(
            "SELECT 1 FROM nodes WHERE service = ?", (payload.service,)
        ).fetchone()
        if exists is None:
            raise UnknownService(
                f"service {payload.service!r} is not part of the current graph"
            )

        rejection = check_lease_for_report(
            conn,
            payload.service,
            payload.term,
            payload.collector_id,
            read_lease_clock(conn),
        )

        if rejection is None:
            row = conn.execute(
                "SELECT status, last_seq FROM service_state WHERE service = ?",
                (payload.service,),
            ).fetchone()

            if row is not None and payload.seq < row["last_seq"]:
                rejection = ReportConflict(
                    f"stale report: seq {payload.seq} < last_seq {row['last_seq']} "
                    f"for service {payload.service!r}; state is not rolled back"
                )
            elif row is not None and payload.seq == row["last_seq"]:
                if row["status"] != wanted:
                    rejection = ReportConflict(
                        f"conflicting report for seq {payload.seq} of service "
                        f"{payload.service!r}: already recorded {row['status']!r}, "
                        f"cannot change to {wanted!r}"
                    )
                else:
                    applied = False
                    duplicate = True
                    current_status = row["status"]
            else:
                applied = True
                duplicate = False
                current_status = wanted

            if rejection is None:
                if applied:
                    conn.execute(
                        "INSERT INTO service_state (service, status, last_seq) "
                        "VALUES (?, ?, ?) "
                        "ON CONFLICT(service) DO UPDATE SET status = excluded.status, "
                        "last_seq = excluded.last_seq",
                        (payload.service, wanted, payload.seq),
                    )
                conn.execute(
                    "INSERT INTO events (service, seq, status, applied) VALUES (?, ?, ?, ?)",
                    (payload.service, payload.seq, wanted, int(applied)),
                )
                result = {
                    "applied": applied,
                    "duplicate": duplicate,
                    "service": payload.service,
                    "seq": payload.seq,
                    "status": payload.status,
                    "current_status": current_status,
                    "last_seq": payload.seq,
                }

    # Committed: safe to report the rejection without any state having moved.
    if rejection is not None:
        raise rejection
    assert result is not None
    return result
