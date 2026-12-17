"""Errors of the CRUD services, shared by the UI, the REST API and the MCP tools.

A ``DomainError`` carries the HTTP status, a stable ``code``, a message for the user and
optional ``details`` (the field errors of a form, the issues of a validation). A service
raises it; each entry point turns it its own way: the REST views answer
``{"error": {"code", "message", "details"}}``, the MCP tools a tool result with ``isError``,
the UI views show ``form`` again (or a toast). Nothing else reaches the client: an unexpected
exception is logged and answered with a generic message and the request id.
"""

from typing import Any


class DomainError(Exception):
    """An error a service raises and its entry point answers as is.

    ``form`` is the bound Django form behind a refusal, when there is one: the UI shows it again
    with its errors.
    """

    status = 400
    code = "bad_request"

    def __init__(
        self, message: str, *, code: str | None = None, details: Any = None, form=None
    ) -> None:
        """Keep the message, an optional code override, the details and the form."""
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        self.details = details
        self.form = form

    def as_dict(self) -> dict:
        """Return the ``error`` object of the answer."""
        return {"code": self.code, "message": self.message, "details": self.details}


class BadRequest(DomainError):
    """The request does not have the expected shape (400)."""


class Unauthorized(DomainError):
    """No valid token (401)."""

    status = 401
    code = "unauthorized"


class Forbidden(DomainError):
    """The user, or the scope of the token, does not allow this (403)."""

    status = 403
    code = "forbidden"


class NotFound(DomainError):
    """No such object, or none the user may see (404: an object is not revealed)."""

    status = 404
    code = "not_found"


class Conflict(DomainError):
    """The object is not in a state that allows this, or changed meanwhile (409)."""

    status = 409
    code = "conflict"


class TooLarge(DomainError):
    """The body is over the limit of the endpoint (413)."""

    status = 413
    code = "too_large"


class Invalid(DomainError):
    """The request is well formed but its values are refused (422)."""

    status = 422
    code = "invalid"


def form_errors(form) -> dict[str, list[str]]:
    """Return the errors of a bound Django form, ``__all__`` for those of no field."""
    return {field: [str(error) for error in errors] for field, errors in form.errors.items()}


def invalid_form(form, message: str = "Check the fields.") -> Invalid:
    """Return the 422 error of an invalid form, its field errors as the details."""
    errors = form_errors(form)
    first = next((items[0] for items in errors.values() if items), "")
    return Invalid(f"{message} {first}".strip(), details={"fields": errors}, form=form)
