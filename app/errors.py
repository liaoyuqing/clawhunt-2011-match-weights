"""Domain errors mapped one to one onto HTTP status codes.

The service layer raises these; the API layer translates them. Keeping the
translation in one place is what makes the 422 (weight sum) and 409 (concurrent
activation, non draft edit) behaviour identical for the HTTP interface and for
the replay tooling.
"""
from __future__ import annotations

from typing import Any, Sequence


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


class ServiceUnavailableError(ServiceError):
    status_code = 503
    code = "service_unavailable"


class MissingIdentityError(UnauthorizedError):
    """No signed identity header: unauthenticated, never anonymous."""

    code = "missing_identity"


class InvalidIdentityError(UnauthorizedError):
    """The header is malformed, or its signature does not match its claims."""

    code = "invalid_identity"


class ExpiredIdentityError(UnauthorizedError):
    """The signature is well formed but its timestamp is outside the window."""

    code = "expired_identity"


class LegacyIdentityHeaderError(ForbiddenError):
    """A pre signature header was presented. Refused outright."""

    code = "legacy_identity_header"


class UnknownRoleError(ForbiddenError):
    """The signature is valid but names a role outside the catalogue."""

    code = "unknown_role"


class IdentityUnavailableError(ServiceUnavailableError):
    """The signing key vanished or drifted after start up. Fail closed."""

    code = "identity_unavailable"


class MissingFeatureError(ValidationFailure):
    """A snapshot lacks one or more feature keys.

    Fail closed by default: a missing key means the stored data drifted or was
    corrupted, and scoring it as zero would quietly change what the historical
    recommendation means. Callers that knowingly replay an older snapshot pass
    allow_missing_features=true, and that relaxation is reported in the result.
    """

    code = "missing_feature_keys"

    def __init__(self, missing_keys: Sequence[str], **details: Any) -> None:
        ordered = [str(key) for key in missing_keys]
        super().__init__(
            "snapshot is missing feature key(s): " + ", ".join(ordered),
            missing_feature_keys=ordered,
            **details,
        )
        self.missing_keys = ordered
