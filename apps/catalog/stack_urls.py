"""URLs of the stacks: ``/stacks/new``, ``/stacks/<id>/``. The stacks are listed on
the Templates page."""

from django.urls import path

from apps.catalog import views

app_name = "stacks"

urlpatterns = [
    path("new", views.StackCreateView.as_view(), name="new"),
    path("<int:pk>/", views.StackDetailView.as_view(), name="detail"),
    path("<int:pk>/enable", views.StackEnableView.as_view(), name="enable"),
    path("<int:pk>/disable", views.StackEnableView.as_view(enabled=False), name="disable"),
    path("<int:pk>/delete", views.StackDeleteView.as_view(), name="delete"),
]
