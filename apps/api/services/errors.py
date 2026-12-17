"""Errors of the public API and the MCP tools: those of the CRUD services.

``ApiError`` is the name the API layer keeps for ``apps.core.errors.DomainError``.
"""

from apps.core.errors import (
    BadRequest,
    Conflict,
    DomainError,
    Forbidden,
    Invalid,
    NotFound,
    TooLarge,
    Unauthorized,
    form_errors,
    invalid_form,
)

ApiError = DomainError

__all__ = [
    "ApiError",
    "BadRequest",
    "Conflict",
    "DomainError",
    "Forbidden",
    "Invalid",
    "NotFound",
    "TooLarge",
    "Unauthorized",
    "form_errors",
    "invalid_form",
]
