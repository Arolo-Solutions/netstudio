"""URLs of the metrics app: chart data of the host and lab pages."""

from django.urls import path

from apps.hosts.metrics import views

app_name = "metrics"

urlpatterns = [
    path("hosts/<int:pk>/series", views.HostSeriesView.as_view(), name="host-series"),
    path("hosts/<int:pk>/lab-series", views.HostLabSeriesView.as_view(), name="host-lab-series"),
    path("labs/<int:lab_id>/series", views.LabSeriesView.as_view(), name="lab-series"),
]
