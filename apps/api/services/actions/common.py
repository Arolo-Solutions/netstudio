"""Helpers shared by the actions: reading plain values, wrapping text as an upload.

They live in ``apps.core.args`` (the CRUD services read their data with them too).
"""

from apps.core.args import as_upload, bool_arg, list_arg, text_arg

__all__ = ["as_upload", "bool_arg", "list_arg", "text_arg"]
