"""Views of the daemon API, one file per view group."""

from apps.daemonapi.views.builds import BuildArchiveView, BuildRecipeView, BuildVendorFileView
from apps.daemonapi.views.daemon import EnrollView, HeartbeatView, InventoryView
from apps.daemonapi.views.images import ImageArchiveView
from apps.daemonapi.views.jobs import ClaimJobView, JobLogView, JobResultView, NextJobView
from apps.daemonapi.views.readiness import ReadinessView
from apps.daemonapi.views.stats import StatsView
from apps.daemonapi.views.terminals import CapturePcapView, TerminalOutputView, TerminalPollView
from apps.daemonapi.views.volume_archives import VolumeArchiveView

__all__ = [
    "VolumeArchiveView",
    "BuildArchiveView",
    "CapturePcapView",
    "BuildRecipeView",
    "BuildVendorFileView",
    "ClaimJobView",
    "EnrollView",
    "HeartbeatView",
    "ImageArchiveView",
    "InventoryView",
    "JobLogView",
    "JobResultView",
    "NextJobView",
    "ReadinessView",
    "StatsView",
    "TerminalOutputView",
    "TerminalPollView",
]
