"""Domain errors raised by the workshop service.

Each error carries a deterministic machine code and optional structured
details.  All validation runs before or inside a database transaction, so a
rejected request leaves no partial writes behind.
"""

from __future__ import annotations

from typing import Any


class WorkshopError(Exception):
    status = 400
    code = "INVALID_REQUEST"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status: int | None = None,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status is not None:
            self.status = status
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"error": self.code, "message": self.message}
        payload.update(self.details)
        return payload


class NotFound(WorkshopError):
    status = 404
    code = "NOT_FOUND"


class Conflict(WorkshopError):
    status = 409
    code = "CONFLICT"


class Forbidden(WorkshopError):
    status = 403
    code = "FORBIDDEN"
