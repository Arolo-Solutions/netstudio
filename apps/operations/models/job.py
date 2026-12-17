"""A unit of work for the daemon of one host (its job type)."""

from django.db import models


class Job(models.Model):
    """Work a daemon claims, runs and reports on. Only ``apps.operations`` creates jobs.

    Jobs of one operation run in ``sequence`` order: a job is handed out once every job
    before it succeeded. A failed job fails its operation.
    """

    class Type(models.TextChoices):
        """Job types."""

        HOST_FACTS = "host.facts", "Host facts"
        IMAGES_ENSURE = "images.ensure", "Load images"
        IMAGES_REMOVE = "images.remove", "Remove images"
        LAB_DEPLOY = "lab.deploy", "Deploy lab"
        LAB_DESTROY = "lab.destroy", "Destroy lab"
        LAB_STOP_NODES = "lab.stop_nodes", "Stop nodes"
        LAB_START_NODES = "lab.start_nodes", "Start nodes"
        NODE_RESTART = "node.restart", "Restart node"
        LAB_INSPECT = "lab.inspect", "Inspect lab"
        CONFIG_SAVE = "config.save", "Save configurations"
        VOLUMES_REMOVE = "volumes.remove", "Remove volumes"
        LAB_READ_TOPOLOGY = "lab.read_topology", "Read a lab started by hand"
        LAB_DESTROY_UNMANAGED = "lab.destroy_unmanaged", "Stop a lab started by hand"
        HOST_DISK_USAGE = "host.disk_usage", "Read disk usage"
        HOST_PRUNE = "host.prune", "Free disk space"
        IMAGE_BUILD = "image.build", "Build image"
        TERMINAL_SESSION = "terminal.session", "Terminal session"
        TOOL_PROVISION = "tool.provision", "Provision tool"
        LAB_RECREATE_NODES = "lab.recreate_nodes", "Recreate nodes"
        CONTAINER_LOGS = "container.logs", "Read a log"
        VOLUME_LIST = "volume.list", "List a volume folder"
        VOLUME_READ = "volume.read", "Read a volume file"
        NODE_EXEC = "node.exec", "Run command"
        DAEMON_UPGRADE = "daemon.upgrade", "Update daemon"
        VOLUME_EXPORT = "volume.export", "Export a volume"
        VOLUME_IMPORT = "volume.import", "Import a volume"

    class Status(models.TextChoices):
        """Status of a job."""

        QUEUED = "queued", "Queued"
        CLAIMED = "claimed", "Claimed"
        RUNNING = "running", "Running"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"
        EXPIRED = "expired", "Expired"

    #: Statuses of a job a daemon holds.
    HELD_STATUSES = (Status.CLAIMED, Status.RUNNING)
    #: Statuses a daemon can report as the result of a job.
    RESULT_STATUSES = (Status.SUCCEEDED, Status.FAILED)

    operation = models.ForeignKey(
        "operations.Operation", on_delete=models.CASCADE, related_name="jobs"
    )
    host = models.ForeignKey("hosts.Host", on_delete=models.CASCADE, related_name="jobs")
    type = models.CharField(max_length=32, choices=Type.choices)
    payload = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED)
    sequence = models.PositiveSmallIntegerField(
        default=0, help_text="Order of the job within its operation."
    )
    claimed_at = models.DateTimeField(null=True, blank=True)
    heartbeat_at = models.DateTimeField(
        null=True, blank=True, help_text="Last sign of life of the job from the daemon."
    )
    finished_at = models.DateTimeField(null=True, blank=True)
    attempt = models.PositiveSmallIntegerField(default=0, help_text="Number of claims.")
    log_seq = models.PositiveIntegerField(
        default=0,
        help_text="Number of the last log line stored for this claim (a retried /log call "
        "sends lines already stored: they are skipped).",
    )
    progress = models.JSONField(
        default=dict, blank=True, help_text="Last progress reported in a heartbeat."
    )
    result = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True, help_text="Message of a failed job, shown as is.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "jobs"
        verbose_name = "job"
        verbose_name_plural = "jobs"
        ordering = ["operation_id", "sequence"]
        constraints = [
            models.UniqueConstraint(
                fields=["operation", "sequence"], name="operations_job_operation_sequence"
            ),
        ]
        indexes = [
            models.Index(fields=["host", "status", "id"], name="operations_job_host_queue"),
        ]

    def __str__(self) -> str:
        """Return the type, the id and the status."""
        return f"{self.type} #{self.pk} ({self.status})"

    @property
    def is_held(self) -> bool:
        """Return True while the daemon holds the job (claimed or running)."""
        return self.status in self.HELD_STATUSES

    @property
    def is_finished(self) -> bool:
        """Return True once the job has a final status."""
        return self.status in (self.Status.SUCCEEDED, self.Status.FAILED, self.Status.EXPIRED)
