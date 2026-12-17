"""A user-visible operation: what the Activity page lists."""

from datetime import UTC

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.db.models.functions import Concat
from django.utils import timezone

from apps.core.apicontext import current_token_name

#: Time prefix of every log line, in UTC (``Operation.append_log``).
LOG_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

#: Kind of the "Refresh state" of a lab: listed in the lab activity, blocks nothing.
LAB_REFRESH_KIND = "lab_refresh"
#: Kind of a web terminal: the audit of a session, open for hours, which
#: must not block the lab either.
TERMINAL_KIND = "terminal"
#: Operations that hold their lab while active: not the Git ones (their own index)
#: nor a state refresh, which only asks the host for a report and must not block the lab, nor a
#: terminal.
#: Kinds of the read-only requests of the instance panel (the log of a container, the files of
#: a volume): they hold nothing and are not listed in the activity.
READ_KINDS = ("container_logs", "volume_browse")
HOLDS_LAB = (
    ~Q(kind__startswith="git_")
    & ~Q(kind=LAB_REFRESH_KIND)
    & ~Q(kind=TERMINAL_KIND)
    & ~Q(kind__in=READ_KINDS)
)


class Operation(models.Model):
    """Something a user (or NetStudio) asked for, carried out by one or more jobs.

    A lab has at most one active lab operation (``HOLDS_LAB``) and one active Git operation:
    two partial unique indexes on ``lab``. A ``lab_refresh`` and a ``terminal`` are in
    neither.
    """

    class Kind(models.TextChoices):
        """Kinds of operation."""

        LAB_START = "lab_start", "Start lab"
        LAB_STOP = "lab_stop", "Stop lab"
        LAB_PAUSE = "lab_pause", "Pause lab"
        LAB_RESUME = "lab_resume", "Resume lab"
        LAB_FORCE_STOP = "lab_force_stop", "Force stop lab"
        LAB_REDEPLOY = "lab_redeploy", "Apply now"
        LAB_DELETE = "lab_delete", "Delete lab"
        NODE_RESTART = "node_restart", "Restart node"
        NODE_STOP = "node_stop", "Stop node"
        NODE_START = "node_start", "Start node"
        CONFIG_EXTRACT = "config_extract", "Extract configurations"
        FORWARD_CHANGE = "forward_change", "Change port forwards"
        TOPOLOGY_SAVE = "topology_save", "Save topology"
        VOLUME_CLEAR = "volume_clear", "Clear volume"
        VOLUME_REMOVE = "volume_remove", "Remove volumes"
        IMAGE_PULL = "image_pull", "Pull image"
        IMAGE_UPLOAD = "image_upload", "Upload image"
        IMAGE_PUSH = "image_push", "Send image"
        IMAGE_REMOVE = "image_remove", "Remove image"
        IMAGE_BUILD = "image_build", "Build image"
        HOST_CHECK = "host_check", "Check host"
        HOST_DISK_USAGE = "host_disk_usage", "Read disk usage"
        HOST_PRUNE = "host_prune", "Free disk space"
        LAB_REFRESH = LAB_REFRESH_KIND, "Refresh state"
        STATE_REFRESH = "state_refresh", "State refresh"
        GIT_COMMIT = "git_commit", "Git commit"
        GIT_PUSH = "git_push", "Git push"
        GIT_PULL = "git_pull", "Git pull"
        UNMANAGED_READ = "unmanaged_read", "Read a lab started by hand"
        UNMANAGED_DESTROY = "unmanaged_destroy", "Stop a lab started by hand"
        TERMINAL = TERMINAL_KIND, "Terminal"
        TOOL_PROVISION = "tool_provision", "Provision tool"
        STACK_RESET = "stack_reset", "Reset tool"
        SERVICES_ENABLE = "services_enable", "Enable management services"
        CONTAINER_LOGS = "container_logs", "Read a log"
        VOLUME_BROWSE = "volume_browse", "Read a volume"
        NODE_EXEC = "node_exec", "Run command"
        DAEMON_UPGRADE = "daemon_upgrade", "Update daemon"
        LAB_MOVE = "lab_move", "Move lab"

    class Status(models.TextChoices):
        """Status of an operation (``waiting_user``: a failed step waits for the user to choose)."""

        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        WAITING_USER = "waiting_user", "Waiting for the user"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    #: Statuses of an operation that is not over yet.
    ACTIVE_STATUSES = (Status.QUEUED, Status.RUNNING, Status.WAITING_USER)
    #: Key of ``options``: True while NetStudio still has jobs to add to the operation (Apply
    #: now creates its destroy and start jobs once the extraction is over).
    MORE_JOBS_OPTION = "more_jobs"

    kind = models.CharField(max_length=32, choices=Kind.choices)
    host = models.ForeignKey(
        "hosts.Host",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="operations",
        help_text="Host the operation is about, when it is about one.",
    )
    lab = models.ForeignKey(
        "labs.Lab",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="operations",
        help_text="Lab the operation is about; kept empty in the activity once it is deleted.",
    )
    image = models.ForeignKey(
        "catalog.Image",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="operations",
        help_text="Image the operation is about (pull, upload, send to a host, remove).",
    )
    lab_name = models.CharField(
        max_length=100, blank=True, help_text="Name of the lab when the operation was created."
    )
    host_name = models.CharField(
        max_length=100, blank=True, help_text="Name of the host when the operation was created."
    )
    image_reference = models.CharField(
        max_length=400,
        blank=True,
        help_text="Reference of the image when the operation was created.",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="operations",
        help_text="Who asked for it; empty for NetStudio's own operations.",
    )
    api_token_name = models.CharField(
        max_length=100,
        blank=True,
        help_text="Name of the API token the user asked through, when they did.",
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    summary = models.CharField(
        max_length=500, blank=True, help_text="One line shown in the activity, e.g. the error."
    )
    options = models.JSONField(default=dict, blank=True, help_text="Choices the user made.")
    log = models.TextField(blank=True, help_text="Log lines of the operation and its jobs.")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "operations"
        verbose_name = "operation"
        verbose_name_plural = "operations"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["host", "-created_at"], name="operations_operation_host"),
            models.Index(fields=["status"], name="operations_operation_status"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["lab"],
                condition=Q(status__in=["queued", "running", "waiting_user"]) & HOLDS_LAB,
                name="operations_operation_one_lab_operation",
            ),
            models.UniqueConstraint(
                fields=["lab"],
                condition=Q(status__in=["queued", "running", "waiting_user"])
                & Q(kind__startswith="git_"),
                name="operations_operation_one_git_operation",
            ),
        ]

    def __str__(self) -> str:
        """Return the kind and the status."""
        return f"{self.get_kind_display()} #{self.pk} ({self.status})"

    def save(self, *args, **kwargs) -> None:
        """Keep the names of the lab, host and image, shown in the activity once they are gone.

        An operation created during a request of an API token records the token name
        (``apps.core.apicontext``): the activity says "via API token <name>".
        """
        if self._state.adding:
            self._keep_names()
            if not self.api_token_name:
                self.api_token_name = (current_token_name() or "")[:100]
        super().save(*args, **kwargs)

    def _keep_names(self) -> None:
        """Copy the name of the lab, host and image the operation is about."""
        if self.lab_id is not None and not self.lab_name:
            self.lab_name = self.lab.name
        if self.host_id is not None and not self.host_name:
            self.host_name = self.host.name
        if self.image_id is not None and not self.image_reference:
            self.image_reference = self.image.reference

    @property
    def is_active(self) -> bool:
        """Return True while the operation is not over."""
        return self.status in self.ACTIVE_STATUSES

    @property
    def awaits_more_jobs(self) -> bool:
        """True while the operation must not end with its last job (Apply now).

        It waits for the user (``waiting_user``) or for NetStudio to add jobs
        (``MORE_JOBS_OPTION``).
        """
        if self.status == self.Status.WAITING_USER:
            return True
        return bool((self.options or {}).get(self.MORE_JOBS_OPTION))

    def mark_running(self, now=None) -> None:
        """Move a queued operation to ``running`` when its first job is claimed."""
        if self.status != self.Status.QUEUED:
            return
        self.status = self.Status.RUNNING
        self.started_at = now or timezone.now()
        self.save(update_fields=["status", "started_at", "updated_at"])

    def finish(self, status: str, summary: str = "", now=None) -> None:
        """End the operation with ``status`` (succeeded, failed or cancelled)."""
        if status not in (self.Status.SUCCEEDED, self.Status.FAILED, self.Status.CANCELLED):
            raise ValueError(f"{status} is not a final operation status")
        now = now or timezone.now()
        self.status = status
        self.started_at = self.started_at or now
        self.finished_at = now
        if summary:
            self.summary = summary[:500]
        self.save(update_fields=["status", "started_at", "finished_at", "summary", "updated_at"])

    def append_log(self, lines: list[str]) -> None:
        """Append ``lines`` to the log in one UPDATE, so that concurrent writers keep each other.

        Each line is stored as ``<UTC time> <text>`` (``LOG_TIME_FORMAT``): the live log and
        the activity show the time in the display time zone. A line break inside a
        line is kept as a new line of the same time. The in-memory ``log`` is not refreshed.
        """
        if not lines:
            return
        now = timezone.now()
        stamp = now.astimezone(UTC).strftime(LOG_TIME_FORMAT)
        text = "".join(
            f"{stamp} {part}\n" for line in lines for part in (str(line).splitlines() or [""])
        )
        Operation.objects.filter(pk=self.pk).update(
            log=Concat(models.F("log"), models.Value(text)), updated_at=now
        )
