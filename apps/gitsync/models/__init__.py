"""Models of the gitsync app, one file per model."""

from apps.gitsync.models.git_file_state import GitFileState
from apps.gitsync.models.git_remote import GitRemote

__all__ = ["GitFileState", "GitRemote"]
