"""Domain errors mapped one to one onto HTTP status codes.

The service layer raises these; the API layer translates them. Keeping the
translation in one place is what makes the 422 (weight sum) and 409 (concurrent
activation, non draft edit) behaviour identical for the HTTP interface and for
the replay tooling.
"""
from __future__ import annotations

from typing import Any


class ServiceError(Exception):
    """Base class carrying the HTTP status and a stable error code."""

    status_code = 400
    code = "bad_request"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details: dict[str, Any] = details

    def payload(self) -> dict[str, Any]:
        body: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.details:
            body["details"] = self.details
        return body


class UnauthorizedError(ServiceError):
    status_code = 401
    code = "unauthorized"


class ForbiddenError(ServiceError):
    status_code = 403
    code = "forbidden"


class NotFoundError(ServiceError):
    status_code = 404
    code = "not_found"


class ConflictError(ServiceError):
    status_code = 409
    code = "conflict"


class ValidationFailure(ServiceError):
    """A rejected value: mapped to 422, the status the order asks for."""

    status_code = 422
    code = "invalid_configuration"
