"""Error handlers wired in ``config/urls.py``.

The pages themselves are templates: ``403.html`` inside the shell, ``404.html`` and ``500.html``
on ``base_error.html``.

"""

from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.template.loader import render_to_string

from apps.core.htmx import hx_notify, hx_trigger, is_htmx, vary_on_htmx
from apps.core.mixins import LabAdminOnly, LabReadOnly

#: Methods that only read: their 403 fragment replaces the content that was asked for.
SAFE_METHODS = ("GET", "HEAD")


def permission_denied(request: HttpRequest, exception: PermissionDenied) -> HttpResponse:
    """Render the 403 page, or a bare fragment for an HTMX request.

    The text names the cause: the role, a read-only access on the lab (``LabReadOnly``), which
    only the owner of the lab can raise, or a write access where admin is needed
    (``LabAdminOnly``: delete the lab). ``static/js/main.js`` lets htmx swap 403
    responses, so a refused GET (a tab, a dialog) shows the fragment in its target. A refused
    action (POST from a form) must not wipe the page it was sent from, with the text typed in
    it: the response is not swapped (``HX-Reswap: none``) and an error toast says why, in the
    plain sentences of the callout (its title would only repeat them). It also fires
    ``lab-access``: such a refusal comes from a page loaded before the access changed (a role
    made Viewer, a share made read-only), so the head of a lab page (``#lab-live``, its actions
    and "Read-only access" chip) reloads to tell the truth; the rest of the page stays.
    """
    context = {
        "lab_read_only": isinstance(exception, LabReadOnly),
        "lab_admin_only": isinstance(exception, LabAdminOnly),
    }
    if not is_htmx(request):
        return vary_on_htmx(render(request, "403.html", context, status=403))
    response = render(request, "shell/partials/forbidden.html", context, status=403)
    if request.method not in SAFE_METHODS:
        text = render_to_string("shell/partials/forbidden_text.html", context).strip()
        response["HX-Reswap"] = "none"
        hx_notify(response, text, "error")
        hx_trigger(response, "lab-access")
    return vary_on_htmx(response)
