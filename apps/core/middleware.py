"""Middleware of the core app."""

import uuid
from collections.abc import Callable

from django.http import HttpRequest, HttpResponse, QueryDict
from django.utils.cache import add_never_cache_headers

from apps.core.logfilters import request_id

NUL = "\x00"
#: Response header that gives the request id, to find the log lines of a request.
REQUEST_ID_HEADER = "X-Request-ID"


class RequestIdMiddleware:
    """Give each request an id, written on every log line it causes.

    The id lives in the ``request_id`` context variable (read by the logging filter
    ``RequestIdFilter``) and goes back in the ``X-Request-ID`` header. It is not reset when the
    middleware returns: Django logs a 4xx or 5xx (``django.request``) after the middleware
    chain. ``clear_request_id`` resets it on ``request_finished`` (``CoreConfig.ready``).
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        """Keep the next handler."""
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        """Run the request under a new id."""
        value = uuid.uuid4().hex[:12]
        request.request_id = value
        request_id.set(value)
        response = self.get_response(request)
        response[REQUEST_ID_HEADER] = value
        return response


def clear_request_id(**kwargs) -> None:
    """Back to ``-`` once the response is sent (``request_finished``)."""
    request_id.set("-")


class StripNulQueryMiddleware:
    """Drop NUL characters from the query string parameters.

    PostgreSQL text cannot hold NUL, so a ``?q=%00`` that reaches a filter would end in a 500.
    No search or filter has a use for it: it is removed once here, for every list view, rather
    than refused in each one (forms already refuse it in POST data, with a field error).
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        """Keep the next handler."""
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        """Replace ``request.GET`` with a copy without NUL when the query string has one."""
        params = request.GET.lists()
        if any(NUL in key or any(NUL in value for value in values) for key, values in params):
            cleaned = QueryDict(mutable=True)
            for key, values in request.GET.lists():
                for value in values:
                    cleaned.appendlist(key.replace(NUL, ""), value.replace(NUL, ""))
            cleaned._mutable = False
            request.GET = cleaned
        return self.get_response(request)


class NoStoreForUsersMiddleware:
    """Forbid caching of every page served to a signed-in user.

    Lab pages show credentials (Access tab) and state that changes under the user (a deleted
    lab, a share made read-only). Without ``Cache-Control`` the browser keeps them: Back after
    sign-out showed the Access tab of a lab again. Responses that set their own
    ``Cache-Control`` keep it. ``static/js/main.js`` also reloads a page restored from the
    back-forward cache, which some browsers keep even for ``no-store``.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        """Keep the next handler."""
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        """Add ``Cache-Control: no-store, private`` (and friends) for a signed-in user."""
        response = self.get_response(request)
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated and not response.has_header("Cache-Control"):
            add_never_cache_headers(response)
        return response


class DomainErrorMiddleware:
    """Answer the refusals a CRUD service raises, in the pages of the UI.

    A view that calls a service (``labs.services.crud``) already checked access through its
    mixin; this covers what changes in between (a lab deleted by someone else): ``NotFound`` is
    a 404 and ``Forbidden`` a 403, as ``LabAccessMixin`` answers them. The API and MCP views
    catch their errors themselves and never get here.
    """

    def __init__(self, get_response) -> None:
        """Keep the next handler."""
        self.get_response = get_response

    def __call__(self, request):
        """Pass the request on."""
        return self.get_response(request)

    def process_exception(self, request, exception):
        """Turn ``NotFound`` and ``Forbidden`` into the 404 and 403 of Django; others pass."""
        from django.core.exceptions import PermissionDenied
        from django.http import Http404

        from apps.core.errors import Forbidden, NotFound

        if isinstance(exception, NotFound):
            raise Http404(exception.message) from exception
        if isinstance(exception, Forbidden):
            raise PermissionDenied(exception.message) from exception
        return None
