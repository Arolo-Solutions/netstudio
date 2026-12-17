"""HTMX helpers, used by every view instead of header checks copied from view to view.

Server-to-client events go in ``HX-Trigger``: ``notify`` (``{status, message}``) shows a toast,
``close-modal`` (``{modal_id}``, ``"*"`` for every modal) closes a modal. ``static/js/main.js``
handles both.

A form posted from a dialog ends in one of three ways, each with its helper:

- ``end_with_swap``: the response holds the HTML that changed (an out-of-band list, a tab); a
  toast, then the dialog closes once the HTML is swapped;
- ``end_with_event``: an empty response and an event the page listens to (it reloads its part
  itself), a toast, the dialog closed;
- ``end_with_reload``: a Django message, then the page at a URL is loaded again (``HX-Redirect``
  for htmx, a redirect otherwise).

Outside htmx the first two go back to a page with a Django message (``add_message``). A list
swapped out of band after a POST reads the filters of the page the user sees with
``page_query``.
"""

import json
from typing import Any
from urllib.parse import urlsplit

from django.contrib import messages
from django.http import HttpRequest, HttpResponse, QueryDict
from django.shortcuts import redirect
from django.utils.cache import patch_vary_headers

#: Toast kinds ``static/js/main.js`` draws: ``warning`` is the Apply now started on a shared lab.
NOTIFY_STATUSES = ("success", "warning", "error")


def is_htmx(request: HttpRequest) -> bool:
    """Return True when the request comes from htmx (``HX-Request: true``).

    A history restore (``HX-History-Restore-Request``) wants the full page, so it is not
    treated as an HTMX request.
    """
    headers = request.headers
    return headers.get("HX-Request") == "true" and headers.get("HX-History-Restore-Request") != (
        "true"
    )


def page_query(request: HttpRequest) -> QueryDict:
    """Return the query of the page the user sees: ``request.GET`` for a GET, the query of
    ``HX-Current-URL`` for a POST sent by htmx. A form posted from a filtered list ends with
    that list swapped out of band: it reads its filters here, so the list matches the toolbar."""
    if request.method == "GET":
        return request.GET
    return QueryDict(urlsplit(request.headers.get("HX-Current-URL", "")).query)


def vary_on_htmx(response: HttpResponse) -> HttpResponse:
    """Add ``Vary: HX-Request`` to a response whose body depends on the request type."""
    patch_vary_headers(response, ("HX-Request",))
    return response


def hx_redirect(url: str) -> HttpResponse:
    """Return an empty response that makes htmx load ``url`` as a full page."""
    response = HttpResponse(status=204)
    response["HX-Redirect"] = url
    return response


TRIGGER_HEADERS = ("HX-Trigger", "HX-Trigger-After-Swap", "HX-Trigger-After-Settle")


def hx_trigger(
    response: HttpResponse, event: str, detail: Any = None, header: str = "HX-Trigger"
) -> HttpResponse:
    """Add ``event`` (with its ``detail``) to the ``HX-Trigger`` header of ``response``.

    Events already set on the response are kept, so several calls add up. ``header`` picks
    when htmx fires the event: before the swap (``HX-Trigger``), or after it
    (``HX-Trigger-After-Swap``, ``HX-Trigger-After-Settle``), for an event that removes the
    swap target, such as closing the dialog a form was posted from.
    """
    if header not in TRIGGER_HEADERS:
        raise ValueError(f"Unknown trigger header {header!r}, expected one of {TRIGGER_HEADERS}")
    events: dict[str, Any] = {}
    current = response.get(header)
    if current:
        try:
            parsed = json.loads(current)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            events = parsed
        else:
            events = {name.strip(): None for name in current.split(",") if name.strip()}
    events[event] = detail
    response[header] = json.dumps(events)
    return response


def hx_notify(
    response: HttpResponse, message: str, status: str = "success", sticky: bool = False
) -> HttpResponse:
    """Show a toast with ``message`` once htmx has processed ``response``.

    A success toast goes after a few seconds; an error or a warning stays until the user closes
    it (main.js). ``sticky`` keeps a success toast too: the end of a long operation, which the
    user may not be looking at when it comes.
    """
    if status not in NOTIFY_STATUSES:
        raise ValueError(f"Unknown notify status {status!r}, expected one of {NOTIFY_STATUSES}")
    detail = {"status": status, "message": message}
    if sticky:
        detail["sticky"] = True
    return hx_trigger(response, "notify", detail)


def hx_close_modal(response: HttpResponse, modal_id: str = "*") -> HttpResponse:
    """Close the modal ``modal_id`` (every modal with ``"*"``) once htmx has processed it."""
    return hx_trigger(response, "close-modal", {"modal_id": modal_id})


def add_message(request: HttpRequest, message: str, status: str = "success") -> None:
    """Queue a Django message of level ``status`` (one of ``NOTIFY_STATUSES``)."""
    if status not in NOTIFY_STATUSES:
        raise ValueError(f"Unknown notify status {status!r}, expected one of {NOTIFY_STATUSES}")
    getattr(messages, status)(request, message)


def hx_go(request: HttpRequest, url: str) -> HttpResponse:
    """Load ``url`` as a full page: ``HX-Redirect`` for htmx, a redirect otherwise."""
    return hx_redirect(url) if is_htmx(request) else redirect(url)


def end_with_reload(
    request: HttpRequest, url: str, message: str, status: str = "success"
) -> HttpResponse:
    """End a form with a Django ``message``, then load ``url`` again as a full page."""
    add_message(request, message, status)
    return hx_go(request, url)


def end_with_swap(
    response: HttpResponse, message: str, status: str = "success", modal_id: str = "*"
) -> HttpResponse:
    """End a form whose ``response`` holds the HTML that changed: a toast, then the dialog
    ``modal_id`` closes after the swap (closing it first would detach the swap target)."""
    hx_notify(response, message, status)
    hx_trigger(response, "close-modal", {"modal_id": modal_id}, header="HX-Trigger-After-Settle")
    return vary_on_htmx(response)


def end_with_event(
    event: str, message: str, status: str = "success", modal_id: str = "*"
) -> HttpResponse:
    """End a form with ``event`` for the page (it reloads its part itself), a toast and the
    dialog ``modal_id`` closed. htmx fires the events in this order on the element that posted:
    ``event`` bubbles to the page before ``close-modal`` removes the dialog holding the form."""
    response = hx_trigger(HttpResponse(""), event)
    hx_notify(response, message, status)
    return hx_close_modal(response, modal_id)
