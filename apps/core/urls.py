"""URLs of the core app. The home page is the lab list (``/``)."""

from django.urls import path

from apps.core.views import SettingsView, health
from apps.labs.views import LabListView

app_name = "core"

urlpatterns = [
    path("", LabListView.as_view(), name="home"),
    path("health/", health, name="health"),
    path("settings/", SettingsView.as_view(), name="settings"),
]
