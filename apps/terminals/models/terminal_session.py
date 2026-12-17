"""A web terminal to a lab node."""

import secrets

from django.conf import settings
from django.db import models

from apps.terminals.storage import capture_storage


def new_token() -> str:
    """Return the unguessable id of a session in the browser URLs (256 bits)."""
    return secrets.token_urlsafe(32)


class TerminalSession(models.Model):
    """A shell on a node, run by the daemon of the lab host and relayed to the browser.

    The session belongs to the user who opened it: every browser call checks the user and
    their write access on the lab again. Keystrokes and output go through ``TerminalChunk``
    rows; the audit (who, which node, when, how long) is the ``terminal`` operation in the lab
    activity, never the keystrokes.
    """

    class Status(models.TextChoices):
        """Life of a session."""

        PENDING = "pending", "Waiting for the daemon"
        CONNECTING = "connecting", "Connecting"
        OPEN = "open", "Open"
        CLOSING = "closing", "Closing"
        ENDED = "ended", "Ended"

    class Method(models.TextChoices):
        """How the daemon reaches the node."""

        SSH = "ssh", "SSH"
        EXEC = "exec", "Shell in the container"
        CONSOLE = "console", "Serial console"
        CLI = "cli", "CLI in the container"
        CAPTURE = "capture", "Packet capture"

    #: Methods of the Console of a node: one session per node at a time
    #: for the serial console, which takes one client.
    CONSOLE_METHODS = (Method.CONSOLE, Method.CLI)

    #: Statuses of a session that is not over.
    LIVE_STATUSES = (Status.PENDING, Status.CONNECTING, Status.OPEN, Status.CLOSING)
    #: Statuses in which the browser may still type.
    TYPING_STATUSES = (Status.PENDING, Status.CONNECTING, Status.OPEN)

    token = models.CharField(
        max_length=64,
        unique=True,
        default=new_token,
        editable=False,
        help_text="Unguessable id of the session in the browser URLs.",
    )
    lab = models.ForeignKey("labs.Lab", on_delete=models.CASCADE, related_name="terminal_sessions")
    node = models.ForeignKey(
        "labs.Node", on_delete=models.CASCADE, related_name="terminal_sessions"
    )
    host = models.ForeignKey(
        "hosts.Host", on_delete=models.CASCADE, related_name="terminal_sessions"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="terminal_sessions",
        help_text="Who opened it: the only user who can use it.",
    )
    operation = models.OneToOneField(
        "operations.Operation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="terminal_session",
        help_text="The terminal operation of the lab activity (the audit).",
    )
    method = models.CharField(max_length=8, choices=Method.choices)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    end_reason = models.CharField(max_length=300, blank=True, help_text="Why it ended.")
    target = models.CharField(
        max_length=200, blank=True, help_text="What it runs on: admin@172.20.20.3:22, a container."
    )
    container_id = models.CharField(
        max_length=64, blank=True, help_text="Container of the node when it was opened."
    )
    host_key = models.CharField(
        max_length=100, blank=True, help_text="SHA256 fingerprint the node presented (SSH)."
    )
    host_key_changed = models.BooleanField(
        default=False,
        help_text="The key differs from the previous session of the same container.",
    )
    capture_interface = models.CharField(
        max_length=32, blank=True, help_text="Interface of the node a capture runs on."
    )
    capture_filter = models.CharField(max_length=500, blank=True, help_text="tcpdump filter.")
    pcap = models.FileField(
        storage=capture_storage,
        blank=True,
        max_length=200,
        help_text="The pcap of a capture, sent at its end (CAPTURE_ROOT, never served as media).",
    )
    pcap_size = models.BigIntegerField(default=0)
    pcap_error = models.CharField(
        max_length=300, blank=True, help_text="Why no pcap comes, from the job result."
    )
    packets = models.PositiveIntegerField(
        null=True, blank=True, help_text="Packets tcpdump captured, from the job result."
    )
    cols = models.PositiveSmallIntegerField(default=80)
    rows = models.PositiveSmallIntegerField(default=24)
    input_seq = models.PositiveIntegerField(default=0, help_text="Last input chunk number given.")
    input_acked = models.PositiveIntegerField(
        default=0, help_text="Last input chunk the daemon wrote to the node."
    )
    input_given_seq = models.PositiveIntegerField(
        default=0, help_text="Last input chunk handed to the daemon, acknowledged or not."
    )
    input_given_at = models.DateTimeField(
        null=True, blank=True, help_text="When input was last handed to the daemon."
    )
    output_seq = models.PositiveIntegerField(default=0, help_text="Last output chunk stored.")
    output_first_seq = models.PositiveIntegerField(
        default=1, help_text="First output chunk still kept (older ones were dropped)."
    )
    output_kept_bytes = models.PositiveIntegerField(default=0)
    bytes_in = models.BigIntegerField(default=0, help_text="Bytes typed.")
    bytes_out = models.BigIntegerField(default=0, help_text="Bytes the node printed.")
    browser_seen_at = models.DateTimeField(help_text="Last call of the browser.")
    daemon_seen_at = models.DateTimeField(
        null=True, blank=True, help_text="Last poll of the daemon that listed the session."
    )
    last_input_at = models.DateTimeField(help_text="Last keystroke (idle timeout).")
    opened_at = models.DateTimeField(null=True, blank=True)
    closing_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "terminal_sessions"
        verbose_name = "terminal session"
        verbose_name_plural = "terminal sessions"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["host", "status"], name="terminals_session_host_status"),
            models.Index(fields=["user", "status"], name="terminals_session_user_status"),
            models.Index(fields=["node", "-created_at"], name="terminals_session_node"),
        ]

    def __str__(self) -> str:
        """Return the node and the status."""
        return f"Terminal #{self.pk} on {self.node_id} ({self.status})"

    @property
    def is_capture(self) -> bool:
        """True for a packet capture (a read-only session)."""
        return self.method == self.Method.CAPTURE

    @property
    def capture_label(self) -> str:
        """Return ``r1:e1-1``, the end of the link a capture runs on."""
        return f"{self.node.name}:{self.capture_interface}"

    @property
    def is_console(self) -> bool:
        """True for a Console session (serial console or CLI), not a Terminal."""
        return self.method in self.CONSOLE_METHODS

    @property
    def is_live(self) -> bool:
        """True while the session is not over."""
        return self.status in self.LIVE_STATUSES
