"""Errors of the Git services. Their message is safe to show: no secret in it."""

#: Why push is not offered on a lab whose last connection test found read-only access.
READ_ONLY_PUSH = (
    "The last connection test found read-only access: NetStudio cannot push to this "
    "repository. Give it write access, then test the connection again."
)


class GitError(Exception):
    """A Git operation failed; the message says why, for the user."""


class GitHostKeyChanged(GitError):
    """The SSH key of the Git server changed: every Git operation of the lab is refused until a
    user with write access accepts the new key."""

    def __init__(self, message: str = "") -> None:
        """Use the standard message unless one is given."""
        super().__init__(
            message
            or "The key of the Git server changed. Accept the new key in the lab settings "
            "before any Git operation."
        )


class GitBusy(GitError):
    """Another Git operation is running on the working copy of the lab."""


class GitPushRejected(GitError):
    """The branch moved in the repository: the push is refused, pull first.

    NetStudio never force-pushes.
    """

    def __init__(self, message: str = "") -> None:
        """Use the standard message unless one is given."""
        super().__init__(
            message or "Push refused: the branch moved in the repository. Pull first, then push."
        )


class GitReadOnly(GitError):
    """The last connection test found read-only access: no push is attempted."""

    def __init__(self, message: str = "") -> None:
        """Use the standard message unless one is given."""
        super().__init__(message or READ_ONLY_PUSH)
