"""Views of the core app, one file per view group."""

from apps.core.views.health import health
from apps.core.views.settings_page import SettingsView

__all__ = ["SettingsView", "health"]
