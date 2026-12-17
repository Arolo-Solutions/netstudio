"""URLs of the templates: ``/templates/``, ``/templates/<id>/``."""

from django.urls import path

from apps.catalog import views

app_name = "templates"

urlpatterns = [
    path("", views.TemplateListView.as_view(), name="list"),
    path("new", views.TemplateCreateView.as_view(), name="new"),
    path("refill", views.TemplateRefillView.as_view(), name="refill"),
    path("<int:pk>/", views.TemplateDetailView.as_view(), name="detail"),
    path("<int:pk>/refill", views.TemplateRefillView.as_view(), name="refill"),
    path("<int:pk>/disable", views.TemplateDisableView.as_view(), name="disable"),
    path("<int:pk>/enable", views.TemplateEnableView.as_view(), name="enable"),
    path("<int:pk>/delete", views.TemplateDeleteView.as_view(), name="delete"),
]
