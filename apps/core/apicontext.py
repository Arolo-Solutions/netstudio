"""The API token of the request being served.

The public API and the MCP endpoint (``apps.api``) set it for the length of a request
authenticated with a personal API token; ``Operation.save`` reads it, so every operation a
token starts is recorded in the activity "via API token <name>" without the services of the
other apps knowing about tokens. Outside such a request it is None.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

#: Name of the API token whose request is running, or None.
_token_name: ContextVar[str | None] = ContextVar("api_token_name", default=None)


def current_token_name() -> str | None:
    """Return the name of the API token of the running request, or None."""
    return _token_name.get()


@contextmanager
def acting_with_token(name: str) -> Iterator[None]:
    """Run the block as a request of the API token ``name``."""
    reset = _token_name.set(name)
    try:
        yield
    finally:
        _token_name.reset(reset)
