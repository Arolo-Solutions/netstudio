"""Views of the terminals app."""

from apps.terminals.views.captures import CaptureDownloadView, CaptureStartView
from apps.terminals.views.sessions import (
    TerminalCloseView,
    TerminalEndedView,
    TerminalInputView,
    TerminalOpenView,
    TerminalOutputView,
    TerminalPageView,
    TerminalResizeView,
)

__all__ = [
    "CaptureDownloadView",
    "CaptureStartView",
    "TerminalCloseView",
    "TerminalEndedView",
    "TerminalInputView",
    "TerminalOpenView",
    "TerminalOutputView",
    "TerminalPageView",
    "TerminalResizeView",
]
