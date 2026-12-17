"""``GET /api/v1/openapi.json``: the OpenAPI 3.1 document (public: it holds no data)."""

from django.http import HttpRequest, JsonResponse
from django.views import View

from apps.api.openapi import document


class OpenApiView(View):
    """The OpenAPI document of the public API."""

    http_method_names = ["get"]

    def get(self, request: HttpRequest) -> JsonResponse:
        """Return the document."""
        return JsonResponse(document())
