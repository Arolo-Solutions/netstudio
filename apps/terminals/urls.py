"""URLs of the web terminals."""

from django.urls import path

from apps.terminals import views

app_name = "terminals"

urlpatterns = [
    path(
        "labs/<int:lab_id>/nodes/<int:node_id>/terminal",
        views.TerminalOpenView.as_view(),
        name="open",
    ),
    path(
        "labs/<int:lab_id>/nodes/<int:node_id>/console",
        views.TerminalOpenView.as_view(console=True),
        name="console",
    ),
    path("labs/<int:lab_id>/captures/new", views.CaptureStartView.as_view(), name="capture"),
    path(
        "labs/<int:lab_id>/captures/<int:session_id>.pcap",
        views.CaptureDownloadView.as_view(),
        name="pcap",
    ),
    path("terminals/<slug:token>/", views.TerminalPageView.as_view(), name="page"),
    path("terminals/<slug:token>/output", views.TerminalOutputView.as_view(), name="output"),
    path("terminals/<slug:token>/input", views.TerminalInputView.as_view(), name="input"),
    path("terminals/<slug:token>/resize", views.TerminalResizeView.as_view(), name="resize"),
    path("terminals/<slug:token>/close", views.TerminalCloseView.as_view(), name="close"),
    path("terminals/<slug:token>/ended", views.TerminalEndedView.as_view(), name="ended"),
]
