"""URLs of the daemon API, under ``/daemon/v1/``."""

from django.urls import path

from apps.daemonapi import views

app_name = "daemonapi"

urlpatterns = [
    path("enroll", views.EnrollView.as_view(), name="enroll"),
    path("heartbeat", views.HeartbeatView.as_view(), name="heartbeat"),
    path("jobs/next", views.NextJobView.as_view(), name="next-job"),
    path("jobs/<int:job_id>/claim", views.ClaimJobView.as_view(), name="claim-job"),
    path("jobs/<int:job_id>/log", views.JobLogView.as_view(), name="job-log"),
    path("jobs/<int:job_id>/result", views.JobResultView.as_view(), name="job-result"),
    path("inventory", views.InventoryView.as_view(), name="inventory"),
    path("stats", views.StatsView.as_view(), name="stats"),
    path("readiness", views.ReadinessView.as_view(), name="readiness"),
    path("terminals/poll", views.TerminalPollView.as_view(), name="terminal-poll"),
    path("terminals/output", views.TerminalOutputView.as_view(), name="terminal-output"),
    path("terminals/<int:session_id>/pcap", views.CapturePcapView.as_view(), name="capture-pcap"),
    path("images/<int:image_id>/archive", views.ImageArchiveView.as_view(), name="image-archive"),
    path("builds/<int:build_id>/recipe", views.BuildRecipeView.as_view(), name="build-recipe"),
    path(
        "builds/<int:build_id>/vendor-file",
        views.BuildVendorFileView.as_view(),
        name="build-vendor-file",
    ),
    path("builds/<int:build_id>/archive", views.BuildArchiveView.as_view(), name="build-archive"),
    path(
        "volume-archives/<int:archive_id>",
        views.VolumeArchiveView.as_view(),
        name="volume-archive",
    ),
]
