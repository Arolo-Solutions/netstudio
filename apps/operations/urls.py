"""URLs of the operations app: the admin Activity page (``/activity/``) and the
end-of-operation poll of the shell."""

from django.urls import path

from apps.operations import views

app_name = "operations"

urlpatterns = [
    path("", views.ActivityView.as_view(), name="activity"),
    path("export.csv", views.ActivityExportView.as_view(), name="export"),
    path("<int:operation_id>/", views.OperationDetailView.as_view(), name="detail"),
    # Any signed-in user: the end-of-operation toast polled by base.html.
    path("ended/", views.EndedOperationsView.as_view(), name="ended"),
]
