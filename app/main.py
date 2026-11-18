"""FastAPI application: dependency-alert API."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .database import close_connection, get_connection, init_db, write_tx
from .errors import GraphError, LeaseError, LeaseNotFound, NoGraph, ReportConflict, UnknownService
from .graph_service import classify_alerts, get_graph, replace_graph
from .lease_service import claim_lease, lease_status, renew_lease
from .report_service import submit_report
from .schemas import (
    AlertsResponse,
    GraphPayload,
    GraphResponse,
    LeaseClaimPayload,
    LeaseRenewPayload,
    LeaseResponse,
    ReplaceResponse,
    ReportPayload,
    ReportResponse,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Dependency Alert API",
    version="1.0.0",
    description=(
        "Service dependency graph + fault/recovery reports with monotonic "
        "sequence numbers, per-service collector leases (fencing terms) and "
        "upstream-root-cause alert suppression."
    ),
    lifespan=lifespan,
)


@app.middleware("http")
async def _db_session(request: Request, call_next):
    # One SQLite connection per request (thread-local); always released.
    get_connection()
    try:
        return await call_next(request)
    finally:
        close_connection()


@app.exception_handler(GraphError)
async def _graph_error(_: Request, exc: GraphError):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.code, "detail": str(exc)},
    )


@app.exception_handler(ReportConflict)
async def _conflict(_: Request, exc: ReportConflict):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.code, "detail": str(exc)},
    )


@app.exception_handler(UnknownService)
async def _unknown(_: Request, exc: UnknownService):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.code, "detail": str(exc)},
    )


@app.exception_handler(NoGraph)
async def _no_graph(_: Request, exc: NoGraph):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.code, "detail": str(exc)},
    )


@app.exception_handler(LeaseError)
async def _lease_error(_: Request, exc: LeaseError):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.code, "detail": str(exc)},
    )


@app.exception_handler(LeaseNotFound)
async def _lease_missing(_: Request, exc: LeaseNotFound):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.code, "detail": str(exc)},
    )


@app.post("/graph", response_model=ReplaceResponse, status_code=200)
def put_graph(payload: GraphPayload) -> ReplaceResponse:
    """Replace the **whole** dependency graph.

    Invalid payloads (cycles, unknown references, duplicate names/edges) are
    rejected and the previously committed graph is retained.  States of
    same-named services survive the replacement.
    """
    return ReplaceResponse(**replace_graph(payload))


@app.get("/graph", response_model=GraphResponse)
def read_graph() -> GraphResponse:
    """Return the currently committed graph."""
    return get_graph()


@app.post("/reports", response_model=ReportResponse, status_code=200)
def post_report(payload: ReportPayload) -> ReportResponse:
    """Report a service fault or recovery with a per-service increasing seq.

    Once a service's collection lease has been claimed, every report must carry
    the current unexpired ``term`` and the holder's ``collector_id``.  Reports
    from superseded or expired terms are rejected without changing any state.
    """
    return ReportResponse(**submit_report(payload))


@app.post(
    "/services/{service}/lease/claim",
    response_model=LeaseResponse,
    status_code=200,
    tags=["leases"],
)
def claim_service_lease(service: str, payload: LeaseClaimPayload) -> LeaseResponse:
    """Claim the collection lease for a service.

    Returns the fencing ``term`` (strictly increasing), the absolute expiry and
    the current applied ``seq``/state.  A live lease owned by another collector
    is rejected with ``409 lease_held``; an expired one can be taken over, which
    issues ``term + 1``.  A holder re-claiming its own live lease renews it
    without changing the term.
    """
    return LeaseResponse(**claim_lease(service, payload))


@app.post(
    "/services/{service}/lease/renew",
    response_model=LeaseResponse,
    status_code=200,
    tags=["leases"],
)
def renew_service_lease(service: str, payload: LeaseRenewPayload) -> LeaseResponse:
    """Extend a live lease without changing its term.

    Expired or superseded terms cannot be renewed (``409 lease_expired`` /
    ``409 lease_invalid``); the collector must claim again for a higher term.
    """
    return LeaseResponse(**renew_lease(service, payload))


@app.get("/services/{service}/lease", tags=["leases"])
def read_service_lease(service: str) -> dict:
    """Inspect the current lease (holder, term, expiry, activity) for a service."""
    return lease_status(service)


@app.get("/alerts", response_model=AlertsResponse)
def read_alerts() -> AlertsResponse:
    """Return actionable faults, suppressed faults and their upstream root causes."""
    return AlertsResponse(**classify_alerts())


@app.post("/admin/reset", status_code=200)
def admin_reset() -> dict:
    """Clear all data (test/operations helper)."""
    with write_tx() as conn:
        conn.execute("DELETE FROM events")
        conn.execute("DELETE FROM service_state")
        conn.execute("DELETE FROM edges")
        conn.execute("DELETE FROM nodes")
        conn.execute("DELETE FROM graph_meta")
        # A reset is a full wipe: lease rows go too, so term numbering starts
        # over exactly as on a fresh deployment.  The monotonic clock row is
        # kept only so time-based expiry decisions never move backwards.
        conn.execute("DELETE FROM service_leases")
    return {"reset": True}


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}
