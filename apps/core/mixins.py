"""Access mixins. Every view carries one of them.

- ``LoginRequiredMixin``: Django's, plus an HTMX path for an expired session. An anonymous
  HTMX request gets ``HX-Redirect`` to the login page (htmx would otherwise follow the 302 and
  swap the login page into the fragment target), with ``expired=1`` so that it says why.
- ``RoleRequiredMixin``: the user must hold one of ``roles`` (administrators only by default,
  for the admin pages). A refusal raises ``PermissionDenied``: ``handler403``
  (``apps.core.views.errors``) renders the 403 page, or a bare fragment for HTMX.
- ``LabAccessMixin``: the user must have ``access`` (read, write or admin) on the lab named by
  the URL (``labs.services.access``). No access is a 404, so a lab is not revealed; too low an
  access is a 403: ``LabReadOnly`` when the role could write and only the shares of the lab are
  read-only, ``LabAdminOnly`` when write access is not enough (delete, shares), so the 403
  names the right cause.
"""

from collections.abc import Iterable
from urllib.parse import urlsplit

from django.contrib.auth import mixins as auth_mixins
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse

from apps.accounts.roles import Role
from apps.accounts.services import get_role
from apps.core.errors import Forbidden, NotFound
from apps.core.htmx import hx_redirect, is_htmx, vary_on_htmx

#: Query parameter of the login URL when an HTMX request found no session: the page says so.
EXPIRED_PARAM = "expired"


class LabReadOnly(PermissionDenied):
    """A write action on a lab the user may only read, although their role could write.

    The fix is write access from the owner of the lab, not another role: ``handler403``
    (``apps.core.views.errors``) says so.
    """


class LabAdminOnly(PermissionDenied):
    """An admin action (delete the lab) by a user with write access only on the lab.

    The fix is an admin share from the owner (or an administrator): ``handler403`` says so.
    """


def user_has_role(user, roles: Iterable[Role | str]) -> bool:
    """Return True when ``user`` is signed in and holds one of ``roles``.

    A superuser counts as an administrator: the account made by ``createsuperuser`` may have
    no role group yet.
    """
    if not user.is_authenticated:
        return False
    allowed = {str(role) for role in roles}
    if user.is_superuser and Role.ADMINISTRATOR in allowed:
        return True
    role = get_role(user)
    return role is not None and role in allowed


def _path_of(url: str | None) -> str:
    """Return the path and query of ``url`` (``""`` for an empty one)."""
    if not url:
        return ""
    parts = urlsplit(url)
    return f"{parts.path}?{parts.query}" if parts.query else parts.path


class LoginRequiredMixin(auth_mixins.LoginRequiredMixin):
    """Require a signed-in user; on HTMX, send the browser to the login page."""

    def handle_no_permission(self) -> HttpResponse:
        """Redirect an anonymous user to the login page, with ``HX-Redirect`` for HTMX.

        A signed-in user that fails a check of a subclass gets a 403.
        """
        request: HttpRequest = self.request
        if request.user.is_authenticated:
            return super().handle_no_permission()
        # A 302 for a page, an HX-Redirect for htmx: the same URL answers both, so a cache
        # must keep them apart.
        if not is_htmx(request):
            return vary_on_htmx(super().handle_no_permission())
        # Back to the page the user was going to (a tab: ``X-Page-URL`` from main.js), else to
        # the page the fragment was loaded from, not to the fragment URL.
        next_url = (
            _path_of(request.headers.get("X-Page-URL"))
            or _path_of(request.headers.get("HX-Current-URL"))
            or request.get_full_path()
        )
        login = redirect_to_login(next_url, self.get_login_url())
        # A page of the app asked: the session it had expired (or was signed out elsewhere).
        return vary_on_htmx(hx_redirect(f"{login['Location']}&{EXPIRED_PARAM}=1"))


class RoleRequiredMixin(LoginRequiredMixin):
    """Allow only users that hold one of ``roles``.

    Set ``roles`` on the view class or pass it to ``as_view(roles=...)``. Anonymous users go
    to the login page; signed-in users without the role get a 403.
    """

    roles: tuple[Role, ...] = (Role.ADMINISTRATOR,)

    def dispatch(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        """Check the session, then the role, before the view runs."""
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not user_has_role(request.user, self.roles):
            raise PermissionDenied("Role not allowed")
        return super().dispatch(request, *args, **kwargs)


class LabAccessMixin(LoginRequiredMixin):
    """Allow only users with ``access`` on the lab of the URL.

    Set ``access`` (``"read"``, ``"write"`` or ``"admin"``) on the view class or pass it to
    ``as_view(access=...)``; override ``required_access()`` when it depends on the request.
    The lab id comes from the URL keyword ``lab_url_kwarg``. Before the view runs, ``self.lab``
    is the lab and ``self.lab_access`` the user's effective access on it.
    """

    access: str = "read"
    lab_url_kwarg = "lab_id"

    def required_access(self) -> str:
        """Return the access the request needs (``access`` by default)."""
        return self.access

    def dispatch(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        """Check the session, then the access on the lab: 404 without access, 403 if too low."""
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        # Imported here: core is below the apps, it must not load apps.labs at import time.
        from apps.labs.services.access import lab_for

        try:
            lab = lab_for(request.user, kwargs.get(self.lab_url_kwarg), self.required_access())
        except NotFound:
            raise Http404("No lab matches the given query.") from None
        except Forbidden as error:
            if error.code == "viewer_read_only":
                raise PermissionDenied("The viewer role is read-only") from None
            if error.code == "lab_admin_only":
                raise LabAdminOnly("Admin access on this lab is needed") from None
            raise LabReadOnly("Read-only access on this lab") from None
        self.lab = lab
        self.lab_access = lab.api_access
        return super().dispatch(request, *args, **kwargs)
