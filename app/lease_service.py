"""Per-service collector leases (fencing terms).

A collector *claims* a service before it is allowed to report the service's
state.  A successful claim returns a monotonically increasing ``term``, an
absolute expiry and the currently recorded sequence/state.  The claim is a
fence: only the holder of the live term may report, and once a term expires or
is superseded it can never become valid again because the row is updated in
place and ``term`` only ever grows.

Design notes
------------
* **Persistence** - leases live in SQLite, keyed by service name.  Restarting
  the process loses nothing, and a whole-graph replacement (also keyed by
  service name) preserves the lease and its term.
* **Atomicity** - every mutation happens inside the caller's serialized
  ``BEGIN IMMEDIATE`` transaction.  There is no window in which a half-written
  lease or a report with a rejected term is visible.
* **Clock** - expiry uses ``lease_clock``, a monotonic high-water mark stored
  in the database.  It never runs backwards across restarts or wall-clock
  adjustments, so an expired term cannot be revived by turning the clock back.
* **Effective term** - a report is accepted only when its ``term`` is the
  *current* row and ``now < expires_at`` (optionally, the asserted
  ``collector_id`` must be the holder).  Reports for a superseded term, a
  same-term retry after expiry, or a mismatched collector are rejected without
  touching state, sequence or ``/alerts``.
"""
from __future__ import annotations

import time

from .database import read_tx, write_tx
from .errors import (
    LeaseError,
    LeaseExpired,
    LeaseHeld,
    LeaseInvalid,
    LeaseNotFound,
    LeaseRequired,
    UnknownService,
)
from .schemas import LeaseClaimPayload, LeaseRenewPayload

DEFAULT_TTL_SECONDS = 30.0
MAX_TTL_SECONDS = 86400.0

_MS = 1000


def _now_ms() -> int:
    return int(time.time() * _MS)


def _iso(ms: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms / _MS)) + (
        ".%03dZ" % (ms % _MS)
    )


def _clamp_ttl(ttl_seconds: float) -> float:
    return min(max(float(ttl_seconds), 0.001), MAX_TTL_SECONDS)


def _read_clock(conn) -> int:
    """Current lease clock: max(persisted high-water mark, real clock)."""
    row = conn.execute("SELECT last_ms FROM lease_clock WHERE id = 1").fetchone()
    persisted = row["last_ms"] if row is not None else 0
    return max(persisted, _now_ms())


def read_lease_clock(conn) -> int:
    """Public wrapper used by the report path (same clock as leases)."""
    return _read_clock(conn)


def _advance_clock(conn, now_ms: int) -> None:
    """Record the highest lease timestamp this database has ever committed."""
    conn.execute(
        "INSERT INTO lease_clock (id, last_ms) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET last_ms = MAX(lease_clock.last_ms, excluded.last_ms)",
        (now_ms,),
    )


def _require_service(conn, service: str) -> None:
    exists = conn.execute("SELECT 1 FROM nodes WHERE service = ?", (service,)).fetchone()
    if exists is None:
        raise UnknownService(f"service {service!r} is not part of the current graph")


def _state_snapshot(conn, service: str) -> tuple[int, str | None]:
    row = conn.execute(
        "SELECT status, last_seq FROM service_state WHERE service = ?", (service,)
    ).fetchone()
    if row is None:
        return 0, None
    return row["last_seq"], row["status"]


def _lease_row(conn, service: str):
    return conn.execute(
        "SELECT service, term, collector_id, expires_at_ms, acquired_at, renewed_at "
        "FROM service_leases WHERE service = ?",
        (service,),
    ).fetchone()


def _response(
    service: str,
    term: int,
    collector_id: str,
    expires_at_ms: int,
    now_ms: int,
    last_seq: int,
    status: str | None,
    renewed: bool,
) -> dict:
    ttl_seconds = round((expires_at_ms - now_ms) / _MS, 3)
    return {
        "service": service,
        "term": term,
        "collector_id": collector_id,
        "expires_at": _iso(expires_at_ms),
        "expires_at_ms": expires_at_ms,
        "ttl_seconds": ttl_seconds,
        "server_now": _iso(now_ms),
        "server_now_ms": now_ms,
        "last_seq": last_seq,
        "status": status,
        "renewed": renewed,
    }


def claim_lease(service: str, payload: LeaseClaimPayload) -> dict:
    """Claim (or re-claim) the collection lease for a service.

    * no lease yet            -> create term 1
    * live lease, other holder-> ``409 lease_held`` (no change)
    * live lease, same holder -> renew the same term (no term increase)
    * expired lease           -> take over with ``term + 1``

    The takeover and the term bump commit in the same transaction as the
    expiry check, so two racing collectors can never both win.
    """
    ttl = _clamp_ttl(payload.ttl_seconds)
    with write_tx() as conn:
        _require_service(conn, service)
        now_ms = _read_clock(conn)
        row = _lease_row(conn, service)

        if row is not None and row["expires_at_ms"] > now_ms:
            if row["collector_id"] != payload.collector_id:
                raise LeaseHeld(
                    f"service {service!r} is leased by another collector until "
                    f"{_iso(row['expires_at_ms'])} (term {row['term']})"
                )
            # Same holder re-claiming a live lease: renewal, term unchanged.
            term = row["term"]
            expires_at_ms = now_ms + int(ttl * _MS)
            conn.execute(
                "UPDATE service_leases SET expires_at_ms = ?, renewed_at = ? "
                "WHERE service = ?",
                (expires_at_ms, _iso(now_ms), service),
            )
            renewed = True
        else:
            term = 1 if row is None else row["term"] + 1
            expires_at_ms = now_ms + int(ttl * _MS)
            if row is None:
                conn.execute(
                    "INSERT INTO service_leases "
                    "(service, term, collector_id, expires_at_ms, acquired_at, renewed_at) "
                    "VALUES (?, ?, ?, ?, ?, NULL)",
                    (service, term, payload.collector_id, expires_at_ms, _iso(now_ms)),
                )
            else:
                # Update in place: the old term is gone for good.
                conn.execute(
                    "UPDATE service_leases SET term = ?, collector_id = ?, "
                    "expires_at_ms = ?, acquired_at = ?, renewed_at = NULL "
                    "WHERE service = ?",
                    (term, payload.collector_id, expires_at_ms, _iso(now_ms), service),
                )
            renewed = False

        _advance_clock(conn, now_ms)
        last_seq, status = _state_snapshot(conn, service)
        return _response(
            service, term, payload.collector_id, expires_at_ms, now_ms, last_seq, status, renewed
        )


def renew_lease(service: str, payload: LeaseRenewPayload) -> dict:
    """Extend a live lease held by ``collector_id`` at ``term``.

    A renewal never bumps the term.  Expired or superseded terms cannot be
    renewed: the caller must claim again and will receive a higher term.

    An expiry observed here is committed (as a clock high-water mark) before
    the rejection is raised, so a later clock rollback or restart cannot make
    the just-expired term valid again.
    """
    ttl = _clamp_ttl(payload.ttl_seconds)
    rejection: LeaseError | None = None
    result: dict | None = None

    with write_tx() as conn:
        _require_service(conn, service)
        now_ms = _read_clock(conn)
        row = _lease_row(conn, service)
        if row is None:
            raise LeaseNotFound(f"service {service!r} has no lease; claim it first")
        if row["term"] != payload.term or row["collector_id"] != payload.collector_id:
            rejection = LeaseInvalid(
                f"lease term {payload.term} by {payload.collector_id!r} is not the "
                f"current lease for service {service!r} "
                f"(current term {row['term']} by {row['collector_id']!r})"
            )
        elif row["expires_at_ms"] <= now_ms:
            _advance_clock(conn, now_ms)
            rejection = LeaseExpired(
                f"lease term {row['term']} for service {service!r} expired at "
                f"{_iso(row['expires_at_ms'])}; claim again for a new term"
            )
        else:
            expires_at_ms = now_ms + int(ttl * _MS)
            conn.execute(
                "UPDATE service_leases SET expires_at_ms = ?, renewed_at = ? "
                "WHERE service = ?",
                (expires_at_ms, _iso(now_ms), service),
            )
            _advance_clock(conn, now_ms)
            last_seq, status = _state_snapshot(conn, service)
            result = _response(
                service, row["term"], row["collector_id"], expires_at_ms, now_ms,
                last_seq, status, True,
            )

    if rejection is not None:
        raise rejection
    assert result is not None
    return result


def lease_status(service: str) -> dict:
    """Inspect the lease for a service without mutating it."""
    with read_tx() as conn:
        _require_service(conn, service)
        row = _lease_row(conn, service)
        last_seq, status = _state_snapshot(conn, service)
        if row is None:
            now_ms = _now_ms()
            persisted = conn.execute("SELECT last_ms FROM lease_clock WHERE id = 1").fetchone()
            now_ms = max(now_ms, persisted["last_ms"] if persisted is not None else 0)
            return {
                "service": service,
                "leased": False,
                "term": None,
                "collector_id": None,
                "expires_at": None,
                "expires_at_ms": None,
                "ttl_seconds": None,
                "server_now": _iso(now_ms),
                "server_now_ms": now_ms,
                "last_seq": last_seq,
                "status": status,
                "active": False,
            }
        now_ms = _now_ms()
        persisted = conn.execute("SELECT last_ms FROM lease_clock WHERE id = 1").fetchone()
        now_ms = max(now_ms, persisted["last_ms"] if persisted is not None else 0)
        return {
            "service": service,
            "leased": True,
            "term": row["term"],
            "collector_id": row["collector_id"],
            "expires_at": _iso(row["expires_at_ms"]),
            "expires_at_ms": row["expires_at_ms"],
            "ttl_seconds": round(max(row["expires_at_ms"] - now_ms, 0) / _MS, 3),
            "server_now": _iso(now_ms),
            "server_now_ms": now_ms,
            "last_seq": last_seq,
            "status": status,
            "active": row["expires_at_ms"] > now_ms,
            "acquired_at": row["acquired_at"],
            "renewed_at": row["renewed_at"],
        }


def check_lease_for_report(
    conn, service: str, term: int | None, collector_id: str | None, now_ms: int
) -> LeaseError | None:
    """Evaluate the fence for a report inside the caller's write transaction.

    Returns ``None`` when the report may proceed, otherwise the domain error to
    raise **after** the transaction commits.  Rejections therefore never touch
    ``service_state``, ``events`` or ``/alerts``; the only thing a rejection can
    write is the monotonic clock high-water mark (see below), which is what
    keeps an expired term expired across a clock rollback or restart.

    Unleased services keep the original report path (no term required).  Once
    a service has been leased, a matching unexpired term and the holder's
    identity are mandatory.
    """
    row = _lease_row(conn, service)
    if row is None:
        return None

    if term is None:
        return LeaseRequired(
            f"service {service!r} is leased (term {row['term']}); reports must "
            f"include the current term"
        )
    if term != row["term"]:
        # A lower term is a fenced-out predecessor (or an arbitrary stale
        # caller); a higher term was never issued.  Neither can affect state.
        return LeaseInvalid(
            f"term {term} is not the current lease term {row['term']} for "
            f"service {service!r}; report rejected without changing state"
        )
    if collector_id is not None and collector_id != row["collector_id"]:
        # The term alone is the fence; when a caller also asserts an identity it
        # must be the holder's.
        return LeaseInvalid(
            f"collector {collector_id!r} is not the holder of term {row['term']} "
            f"for service {service!r}"
        )
    # Persist the observation before deciding.  If this is the request that
    # sees the lease expire, the high-water mark moves with it, so a later
    # clock rollback (or restart) still sees the term as expired and cannot
    # revive it.
    _advance_clock(conn, now_ms)
    if row["expires_at_ms"] <= now_ms:
        return LeaseExpired(
            f"lease term {term} for service {service!r} expired at "
            f"{_iso(row['expires_at_ms'])}; report rejected"
        )
    return None
