"""Plain-words reasons for raw job errors the user cannot act on as they are (operation log).

A job error is what the daemon reports, often a Docker or containerlab message. When it matches
a known cause, the operation log adds the reason in plain words and the operation summary
shows that reason instead of the raw error (the log keeps both).
"""

#: Docker cannot set the ``security.*`` extended attributes of an image layer: the host is an
#: unprivileged container.
UNPRIVILEGED_CONTAINER = (
    "The host cannot unpack this image: it runs in an unprivileged container (LXC). "
    "Use a VM as lab host."
)

#: Known causes: every fragment (lowercase) must be in the error.
_KNOWN = ((("failed to setxattr", "operation not permitted"), UNPRIVILEGED_CONTAINER),)


def plain_reason(error: str) -> str:
    """Return the plain-words reason of a job ``error``, or ``""`` when none is known."""
    text = error.lower()
    for fragments, reason in _KNOWN:
        if all(fragment in text for fragment in fragments):
            return reason
    return ""
