"""Context processors of the core app."""

from django.http import HttpRequest

from apps.core.menu import build_menu


def shell(request: HttpRequest) -> dict:
    """Add the rail menu (``nav``) to every template rendered with a request.

    Built lazily: pages that do not extend ``base.html`` never reverse the menu URLs.
    """
    return {"nav": lambda: build_menu(request)}
