"""Domain errors mapped to HTTP responses in main.py."""
from __future__ import annotations


class GraphError(Exception):
    """Graph payload is structurally invalid (unknown reference, cycle, ...)."""

    status_code = 422
    code = "invalid_graph"


class ReportConflict(Exception):
    """Same seq with different content, or stale (lower) seq."""

    status_code = 409
    code = "conflict"


class UnknownService(Exception):
    """Report references a service that is not in the current graph."""

    status_code = 404
    code = "unknown_service"


class NoGraph(Exception):
    """No dependency graph has been committed yet."""

    status_code = 409
    code = "no_graph"


class LeaseError(Exception):
    """Base class for per-service collector lease rejections."""

    status_code = 409
    code = "lease_conflict"


class LeaseHeld(LeaseError):
    """A live lease for the service is held by another claim."""

    code = "lease_held"


class LeaseRequired(LeaseError):
    """The service is leased, so reports must carry the current term."""

    code = "lease_required"


class LeaseInvalid(LeaseError):
    """Term/collector does not match the current lease generation."""

    code = "lease_invalid"


class LeaseExpired(LeaseError):
    """The referenced lease generation has expired and cannot be revived."""

    code = "lease_expired"


class LeaseNotFound(Exception):
    """No lease has ever been issued for the service."""

    status_code = 404
    code = "lease_not_found"
