"""The OpenAPI 3.1 document of ``/api/v1/``: valid, and in sync with the URLs."""

import re
from importlib import import_module

from django.conf import settings
from django.test import SimpleTestCase
from openapi_spec_validator import validate

from apps.api import urls
from apps.api.openapi import document

#: Methods a view answers without documenting them.
IMPLICIT = {"options", "head"}


def routes() -> dict[str, set[str]]:
    """Return each REST path (OpenAPI style) with the methods of its view: those of
    ``apps.api.urls`` and those of the edition, under ``api/v1/``."""
    found: dict[str, set[str]] = {}
    patterns = [(str(pattern.pattern), pattern) for pattern in urls.urlpatterns]
    if settings.EDITION.urls:
        # The URL configuration of an edition includes those of its apps.
        edition = import_module(settings.EDITION.urls).urlpatterns
        patterns += [
            (str(pattern.pattern).removeprefix("api/v1/"), pattern)
            for item in edition
            for pattern in getattr(item, "url_patterns", [item])
            if str(pattern.pattern).startswith("api/v1/")
        ]
    for route, pattern in patterns:
        path = "/" + re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", route)
        view = pattern.callback.view_class
        found[path] = set(view.http_method_names) - IMPLICIT
    return found


class OpenApiDocumentTests(SimpleTestCase):
    """``apps.api.openapi.document``."""

    def test_valid_openapi_31(self) -> None:
        """The document passes the OpenAPI 3.1 validator."""
        doc = document()
        self.assertEqual(doc["openapi"], "3.1.0")
        validate(doc)

    def test_same_paths_and_methods_as_the_urls(self) -> None:
        """Every route is documented with its methods, and nothing else is."""
        documented = {
            path: {method for method in item if method in {"get", "post", "put", "patch", "delete"}}
            for path, item in document()["paths"].items()
        }
        self.assertEqual(documented, routes())

    def test_path_parameters_declared(self) -> None:
        """Each ``{param}`` of a path is a declared path parameter of its operations."""
        for path, item in document()["paths"].items():
            names = set(re.findall(r"{(\w+)}", path))
            for method, operation in item.items():
                declared = {p["name"] for p in operation.get("parameters", []) if p["in"] == "path"}
                with self.subTest(path=path, method=method):
                    self.assertEqual(declared, names)
