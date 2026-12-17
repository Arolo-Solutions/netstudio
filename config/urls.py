"""Root URL configuration."""

from django.conf import settings
from django.urls import include, path

from apps.accounts.urls import oidc_urlpatterns
from apps.api.views.mcp import McpView
from apps.catalog.views.moved import MovedView

handler403 = "apps.core.views.errors.permission_denied"

urlpatterns = [
    # The pages and REST routes of the edition, when an add-on package brings some.
    *([path("", include(settings.EDITION.urls))] if settings.EDITION.urls else []),
    path("", include("apps.core.urls")),
    path("", include("apps.accounts.urls")),
    path("labs/", include("apps.labs.urls")),
    path("labs/<int:lab_id>/git/", include("apps.gitsync.urls")),
    path("hosts/", include("apps.hosts.urls")),
    path("images/", include("apps.catalog.images.urls")),
    path("daemon/v1/", include("apps.daemonapi.urls")),
    # Daemons not upgraded yet call the API by its name before the rename (2026-11-03): same
    # views, another instance namespace so that reverse() gives /daemon/v1/.
    path("agent/v1/", include(("apps.daemonapi.urls", "daemonapi"), namespace="agentapi")),
    path("install/", include("apps.daemonapi.install_urls")),
    path("templates/", include("apps.catalog.template_urls")),
    path("stacks/", include("apps.catalog.stack_urls")),
    path("packs/", include("apps.catalog.pack_urls")),
    path("activity/", include("apps.operations.urls")),
    path("metrics/", include("apps.hosts.metrics.urls")),
    path("api/v1/", include("apps.api.urls")),
    path("mcp", McpView.as_view(), name="mcp"),
    path("tokens/", include("apps.api.ui_urls")),
    path("", include("apps.terminals.urls")),
    *oidc_urlpatterns,
    # Page URLs of before 2026-11-12 (the Templates pages were under /catalog/): redirected for
    # good, so that bookmarks and links keep working.
    path("catalog/stacks/<path:rest>", MovedView.as_view(prefix="/stacks/")),
    path("catalog/", MovedView.as_view(prefix="/templates/")),
    path("catalog/<path:rest>", MovedView.as_view(prefix="/templates/")),
]
