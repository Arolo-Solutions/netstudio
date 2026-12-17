"""App configuration of ``apps.api``."""

from django.apps import AppConfig


class ApiConfig(AppConfig):
    """Configuration of the public API app: tokens, REST API and MCP server."""

    name = "apps.api"
    label = "api"
    verbose_name = "Public API"
