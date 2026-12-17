"""REST endpoints of the templates, thin over ``actions.templates``."""

from django.http import HttpRequest, HttpResponse

from apps.api.services.actions import templates
from apps.api.views.base import ApiView, ok


class TemplateListView(ApiView):
    """``GET``, ``POST /templates``."""

    http_method_names = ["get", "post"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return the templates of the studio palette (every role)."""
        return ok({"results": templates.list_templates(self.caller)})

    def post(self, request: HttpRequest) -> HttpResponse:
        """Create a template (administrators)."""
        return ok(templates.create_template(self.caller, self.json()), 201)


class TemplateView(ApiView):
    """``GET``, ``PATCH``, ``DELETE /templates/<id>`` (administrators)."""

    http_method_names = ["get", "patch", "delete"]

    def get(self, request: HttpRequest, template_id: int) -> HttpResponse:
        """Return the template as its page shows it."""
        return ok(templates.get_template(self.caller, template_id))

    def patch(self, request: HttpRequest, template_id: int) -> HttpResponse:
        """Change the fields given."""
        return ok(templates.update_template(self.caller, template_id, self.json()))

    def delete(self, request: HttpRequest, template_id: int) -> HttpResponse:
        """Delete it (409 ``in_use`` while a lab or a stack uses it)."""
        return ok(templates.delete_template(self.caller, template_id))


class TemplateEnabledView(ApiView):
    """``PUT /templates/<id>/enabled``: ``{"enabled": true}``."""

    http_method_names = ["put"]

    def put(self, request: HttpRequest, template_id: int) -> HttpResponse:
        """Show or hide the template in the studio palette."""
        return ok(templates.set_template_enabled(self.caller, template_id, self.json()))


class TemplateDefaultsView(ApiView):
    """``GET /template-defaults``: what the form fills per kind and category."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest) -> HttpResponse:
        """Return the defaults of each kind and category."""
        return ok(templates.template_defaults(self.caller))
