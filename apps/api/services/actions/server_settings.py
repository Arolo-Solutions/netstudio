"""``GET /settings``: the settings of this server, administrators (the Settings page)."""

from apps.api.services.access import Caller
from apps.core.server_settings import server_settings


def get_settings(caller: Caller) -> dict:
    """Return the groups of settings, as the Settings page shows them (no secret value)."""
    caller.require_admin()
    return {"groups": server_settings()}
