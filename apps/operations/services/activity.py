"""What the live log panel and the activity show of an operation.

The log of an operation is text, one line per event, each line prefixed with its UTC time
(``Operation.append_log``). ``log_lines`` reads it back for display, with a level guessed from
the words of the line. ``operation_steps`` turns the jobs of an operation
into the steps of the progress panel; ``activity`` filters the operations of the admin Activity
page.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from django.db.models import Q, QuerySet
from django.utils import timezone

from apps.operations.config_results import FAILED_OPTION
from apps.operations.models import READ_KINDS, Job, Operation
from apps.operations.models.operation import LOG_TIME_FORMAT

_STAMPED = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) (.*)$")
_ERROR = re.compile(r"\b(fail(ed|s|ure)?|error|expired|refused)\b", re.IGNORECASE)
#: A count of none ("0 failed", "0 errors") is not an error.
_NONE = re.compile(r"\b(0|no) (fail(ed|s|ures?)?|errors?)\b", re.IGNORECASE)
_WARNING = re.compile(r"\b(warning|cancelled|ignored|skipped|left on the host)\b", re.IGNORECASE)
_OK = re.compile(r"\b(succeeded|is running|loaded)\b", re.IGNORECASE)

#: Label of each job type as a step of the progress panel (``op-panel``).
#: Log line of the image update check of a start (``apps.operations.services.updates``).
UPDATES_LOG = "updates: checking"

STEP_LABELS: dict[str, str] = {
    Job.Type.HOST_FACTS: "Host check",
    Job.Type.IMAGES_ENSURE: "Image transfer",
    Job.Type.IMAGES_REMOVE: "Remove images",
    Job.Type.LAB_DEPLOY: "Deploy",
    Job.Type.LAB_DESTROY: "Stop lab",
    Job.Type.LAB_STOP_NODES: "Stop nodes",
    Job.Type.LAB_START_NODES: "Start nodes",
    Job.Type.NODE_RESTART: "Restart node",
    Job.Type.LAB_INSPECT: "Inspect",
    Job.Type.CONFIG_SAVE: "Extract configurations",
    Job.Type.VOLUMES_REMOVE: "Remove volumes",
    Job.Type.LAB_DESTROY_UNMANAGED: "Stop the lab started by hand",
}
#: Operations on one node (``options["node"]``), with the verb of their progress panel.
NODE_KINDS: dict[str, str] = {
    Operation.Kind.NODE_RESTART: "Restarting",
    Operation.Kind.NODE_STOP: "Stopping",
    Operation.Kind.NODE_START: "Starting",
}
#: The same operations on several nodes (``options["nodes"]``, the selection of the Nodes tab):
#: their title, then their verb.
NODES_KINDS: dict[str, tuple[str, str]] = {
    Operation.Kind.NODE_RESTART: ("Restart nodes", "Restarting"),
    Operation.Kind.NODE_STOP: ("Stop nodes", "Stopping"),
    Operation.Kind.NODE_START: ("Start nodes", "Starting"),
    Operation.Kind.NODE_EXEC: ("Run command on", "Running a command on"),
}
#: Title of the progress panel of the lab page, per kind of operation.
PANEL_TITLES: dict[str, str] = {
    Operation.Kind.LAB_START: "Starting the lab",
    Operation.Kind.LAB_STOP: "Stopping the lab",
    Operation.Kind.LAB_PAUSE: "Pausing the lab",
    Operation.Kind.LAB_RESUME: "Resuming the lab",
    Operation.Kind.LAB_FORCE_STOP: "Cleaning up after a force stop",
    Operation.Kind.LAB_REDEPLOY: "Applying the port forward changes",
    Operation.Kind.LAB_DELETE: "Deleting the lab",
    Operation.Kind.NODE_RESTART: "Restarting a node",
    Operation.Kind.NODE_STOP: "Stopping a node",
    Operation.Kind.NODE_START: "Starting a node",
    Operation.Kind.VOLUME_CLEAR: "Clearing a volume",
    Operation.Kind.VOLUME_REMOVE: "Removing volumes from the host",
    Operation.Kind.UNMANAGED_DESTROY: "Stopping the lab started by hand",
}
#: Badge of each operation status: CSS class and label.
RESULT_BADGES: dict[str, tuple[str, str]] = {
    Operation.Status.QUEUED: ("badge--gray", "Queued"),
    Operation.Status.RUNNING: ("badge--blue", "Running"),
    Operation.Status.WAITING_USER: ("badge--amber", "Waiting"),
    Operation.Status.SUCCEEDED: ("badge--green", "Success"),
    Operation.Status.FAILED: ("badge--rose", "Failed"),
    Operation.Status.CANCELLED: ("badge--gray", "Cancelled"),
}
#: Badge of an operation that succeeded on some nodes and failed on others (``partly_failed``).
PARTLY_FAILED_BADGE = ("badge--amber", "Partly failed")


def partly_failed(operation: Operation) -> bool:
    """True when ``operation`` succeeded but left nodes out: an extraction or a Run command
    that failed on some of its nodes (``FAILED_OPTION``)."""
    return operation.status == Operation.Status.SUCCEEDED and bool(
        (operation.options or {}).get(FAILED_OPTION)
    )


def result_badge(operation: Operation) -> tuple[str, str]:
    """Return the CSS class and the label of the result of ``operation``."""
    if partly_failed(operation):
        return PARTLY_FAILED_BADGE
    return RESULT_BADGES.get(operation.status, ("badge--gray", operation.status))


#: Filters of the admin Activity page: targets, results and periods, with their labels.
TARGETS = (("lab", "Labs"), ("host", "Hosts"), ("image", "Images"))
RESULTS = (
    ("success", "Success"),
    ("failed", "Failed"),
    ("running", "Running"),
    ("cancelled", "Cancelled"),
)
PERIODS = (("7", "Last 7 days"), ("30", "Last 30 days"), ("all", "All time"))
DEFAULT_PERIOD = "7"
#: Query keys of the filters of the Activity page (and of the API listing), toolbar order.
FILTER_KEYS = ("q", "target", "kind", "result", "user", "period")


def activity_filters(query) -> dict[str, str]:
    """Return the filters of ``activity`` read from ``query`` (a query string or a dict),
    with the default period."""
    filters = {key: str(query.get(key) or "").strip() for key in FILTER_KEYS}
    filters["period"] = filters["period"] or DEFAULT_PERIOD
    return filters


#: The operations ``partly_failed`` reads "Partly failed": succeeded, with failed nodes.
_PARTLY_FAILED = (
    Q(status=Operation.Status.SUCCEEDED, options__has_key=FAILED_OPTION)
    & ~Q(**{f"options__{FAILED_OPTION}": {}})
    & ~Q(**{f"options__{FAILED_OPTION}": []})
    & ~Q(**{f"options__{FAILED_OPTION}": None})
)
#: The operations of each result of the filter. Failed holds the "Partly failed" ones too,
#: Success only those that failed on no node, so that a row is under the filter its badge says.
_RESULT_FILTERS: dict[str, Q] = {
    "success": Q(status=Operation.Status.SUCCEEDED) & ~_PARTLY_FAILED,
    "failed": Q(status=Operation.Status.FAILED) | _PARTLY_FAILED,
    "running": Q(status__in=Operation.ACTIVE_STATUSES),
    "cancelled": Q(status=Operation.Status.CANCELLED),
}


@dataclass(frozen=True)
class LogLine:
    """One line of an operation log: its time (None for a line without one) and level."""

    time: datetime | None
    text: str
    level: str = ""


@dataclass(frozen=True)
class Step:
    """One step of the progress panel: ``done``, ``current``, ``failed`` or ``pending``."""

    number: int
    label: str
    state: str


def line_level(text: str) -> str:
    """Return ``err``, ``warn``, ``ok`` or ``""`` for a log line, from its words."""
    if _ERROR.search(_NONE.sub("", text)):
        return "err"
    if _WARNING.search(text):
        return "warn"
    if _OK.search(text):
        return "ok"
    return ""


def log_lines(log: str) -> list[LogLine]:
    """Read an operation log back: one ``LogLine`` per line, oldest first."""
    lines = []
    for raw in log.splitlines():
        match = _STAMPED.match(raw)
        time, text = None, raw
        if match:
            time = datetime.strptime(match.group(1), LOG_TIME_FORMAT).replace(tzinfo=UTC)
            text = match.group(2)
        lines.append(LogLine(time=time, text=text, level=line_level(text)))
    return lines


def _job_state(job: Job, operation: Operation, previous_done: bool) -> str:
    """Return the step state of ``job`` within ``operation``."""
    if job.status == Job.Status.SUCCEEDED:
        return "done"
    if job.status in (Job.Status.FAILED, Job.Status.EXPIRED):
        return "failed"
    if job.is_held:
        return "current"
    if operation.is_active and previous_done:
        return "current"
    return "pending"


def operation_steps(operation: Operation) -> list[Step]:
    """Return the steps of ``operation``: the checks NetStudio ran, then one per job.

    The checks are done when the operation exists (they run in the request, first step of a start).
    A ``lab.destroy`` before the deploy of a start is the cleanup of what a failed or force
    stopped run left on the host.
    """
    if operation.kind == Operation.Kind.IMAGE_BUILD:
        from apps.catalog.images.services.build import (
            steps as build_steps,  # images import operations
        )

        return [
            Step(number, label, state)
            for number, (label, state) in enumerate(build_steps(operation), start=1)
        ]
    steps = [Step(1, "Checks", "done")]
    previous_done = True
    jobs = list(operation.jobs.order_by("sequence"))
    if operation.kind == Operation.Kind.LAB_START and (
        UPDATES_LOG in operation.log or (not jobs and operation.is_active)
    ):
        # A start with registry images checks and pulls them before its jobs exist.
        state = "done" if jobs else ("current" if operation.is_active else "failed")
        steps.append(Step(2, "Image updates", state))
        previous_done = bool(jobs)
    redeploy = operation.kind == Operation.Kind.LAB_REDEPLOY
    for job in jobs:
        if redeploy and job.type == Job.Type.LAB_DESTROY and UPDATES_LOG in operation.log:
            steps.append(Step(len(steps) + 1, "Image updates", "done"))
        label = STEP_LABELS.get(job.type, job.get_type_display())
        if job.type == Job.Type.LAB_DESTROY and operation.kind == Operation.Kind.LAB_START:
            label = "Clean up"
        if job.type == Job.Type.LAB_DESTROY and operation.kind == Operation.Kind.LAB_FORCE_STOP:
            label = "Clean up the host"
        if job.type == Job.Type.TOOL_PROVISION and operation.kind == Operation.Kind.SERVICES_ENABLE:
            # The services run reuses the provisioning job: it provisions no tool.
            label = "Enable on the nodes"
        state = _job_state(job, operation, previous_done)
        steps.append(Step(len(steps) + 1, label, state))
        previous_done = job.status == Job.Status.SUCCEEDED
    if redeploy and operation.awaits_more_jobs:
        steps.extend(_redeploy_steps(operation, len(steps), previous_done))
    return steps


#: Steps of an Apply now whose destroy and start jobs are not created yet.
REDEPLOY_LATER_STEPS = ("Stop lab", "Deploy", "Inspect")


def _redeploy_steps(operation: Operation, count: int, previous_done: bool) -> list[Step]:
    """Return the steps still to come of an Apply now waiting for its destroy and start jobs.

    The image updates of the lab setting run first when the log shows them; a redeploy that
    waits for the user has no current step.
    """
    labels = list(REDEPLOY_LATER_STEPS)
    if UPDATES_LOG in operation.log:
        labels.insert(0, "Image updates")
    moving = operation.status != Operation.Status.WAITING_USER and previous_done
    return [
        Step(count + index + 1, label, "current" if moving and index == 0 else "pending")
        for index, label in enumerate(labels)
    ]


#: Kinds whose summary says what changed: it is their title.
_SUMMARY_TITLED = (
    Operation.Kind.TOPOLOGY_SAVE,
    Operation.Kind.FORWARD_CHANGE,
    Operation.Kind.HOST_PRUNE,
)


def operation_title(operation: Operation) -> str:
    """Return the one-line name of ``operation`` in the activity, with the user's choices."""
    title, outcome = operation_title_parts(operation)
    return title + outcome


def failure_detail(operation: Operation) -> str:
    """Return the error line under the title of a failed operation in the activity, or "".

    Empty when the title already carries the summary (a Run command, a topology save): the
    row would say it twice.
    """
    if operation.status != Operation.Status.FAILED or not operation.summary:
        return ""
    if operation.summary in operation_title(operation):
        return ""
    return operation.summary


def operation_title_parts(operation: Operation) -> tuple[str, str]:
    """Return the title of ``operation`` and how its configuration extraction went.

    The second part (``", no configuration from leaf1"``, or ``""``) follows the title in the
    activity; an end notification puts it after its verb ("... done, no configuration from
    leaf1"), so that it does not read as part of what was done.
    """
    title = operation.get_kind_display()
    outcome = ""
    options = operation.options or {}
    if operation.kind in NODE_KINDS and options.get("node"):
        title = f"{operation.get_kind_display()} {options['node']}"
    elif operation.kind in NODES_KINDS and (options.get("nodes") or options.get("node")):
        names = options.get("nodes") or [options["node"]]
        title = f"{NODES_KINDS[operation.kind][0]} {_node_names(names)}"
        if operation.summary:
            outcome = f", {operation.summary}"
    elif operation.kind == Operation.Kind.CONFIG_EXTRACT and options.get("nodes"):
        title = f"Configuration extraction: {_node_names(options['nodes'])}"
        if options.get(FAILED_OPTION) and operation.status != Operation.Status.FAILED:
            outcome = f", no configuration from {', '.join(sorted(options[FAILED_OPTION]))}"
    elif operation.kind == Operation.Kind.VOLUME_CLEAR and options.get("labels"):
        title = f"Clear volume {', '.join(options['labels'])}"
    elif operation.kind == Operation.Kind.TERMINAL and options.get("node"):
        what = "Console" if options.get("method") in ("console", "cli") else "Terminal"
        title = f"{what} on {options['node']}"
        if options.get("method") == "capture":
            title = f"Capture on {options['node']}:{options.get('interface', '')}"
        if operation.summary:
            outcome = f", {operation.summary}"
    elif operation.kind == Operation.Kind.LAB_DELETE and options.get("lab_name"):
        title = f"Delete lab {options['lab_name']}"
    elif operation.kind in _SUMMARY_TITLED and operation.summary:
        title = operation.summary
    elif operation.kind in _GIT_KINDS and options.get("result"):
        title = _git_title(operation.kind, options["result"])
    if options.get("extract_configs"):
        outcome += _extraction_text(options)
    return title, outcome


def _extraction_text(options: dict) -> str:
    """Return how the extraction of a stop, a pause or an Apply now ended, for its title."""
    if FAILED_OPTION not in options:
        return ", with configuration extraction"
    failed = options[FAILED_OPTION]
    if failed:
        return f", no configuration from {', '.join(sorted(failed))}"
    return ", configurations extracted"


_GIT_KINDS = (Operation.Kind.GIT_COMMIT, Operation.Kind.GIT_PUSH, Operation.Kind.GIT_PULL)


def _node_names(names: list[str]) -> str:
    """Return ``spine1 v6, fw1 v2``, or ``5 nodes`` beyond three."""
    return f"{len(names)} nodes" if len(names) > 3 else ", ".join(names)


def _git_title(kind: str, result: dict) -> str:
    """Return the title of a finished Git operation from what it did."""
    if kind == Operation.Kind.GIT_COMMIT:
        if not result.get("commit"):
            return "Git commit: no change"
        nodes = _node_names(result.get("nodes", []))
        if result.get("pushed"):
            return f"Git commit and push {result['commit']}: {nodes}"
        return f"Git commit {result['commit']}: {nodes}, not pushed"
    if kind == Operation.Kind.GIT_PUSH:
        if not result.get("pushed"):
            return "Git push: nothing to push"
        return f"Git push {result.get('old') or '(new branch)'}..{result.get('new')}"
    commits = result.get("commits", 0)
    title = f"Git pull: {commits} commit{'s' if commits != 1 else ''}"
    versions = result.get("versions", [])
    return f"{title}, {_node_names(versions)}" if versions else title


def panel_title(operation: Operation) -> str:
    """Return the title of the progress panel of the lab page for ``operation``."""
    if operation.kind in NODE_KINDS and operation.options.get("node"):
        return f"{NODE_KINDS[operation.kind]} {operation.options['node']}"
    names = operation.options.get("nodes") or (
        [operation.options["node"]] if operation.options.get("node") else []
    )
    if operation.kind in NODES_KINDS and names:
        return f"{NODES_KINDS[operation.kind][1]} {_node_names(names)}"
    return PANEL_TITLES.get(operation.kind, operation.get_kind_display())


def duration(operation: Operation) -> timedelta | None:
    """Return how long ``operation`` ran, or None while it is queued, running or waiting.

    The tables are not live: a time "so far" would stay frozen next to a Queued or Running
    badge, so an operation shows a duration only once it ended.
    """
    if operation.status in Operation.ACTIVE_STATUSES or operation.finished_at is None:
        return None
    start = operation.started_at or operation.created_at
    if start is None:
        return None
    return max(operation.finished_at - start, timedelta(0))


def format_duration(value: timedelta | None) -> str:
    """Format a duration for people: ``0.2 s``, ``14 s``, ``3 min 52 s``, ``1 h 05 min``."""
    if value is None:
        return "—"
    seconds = value.total_seconds()
    if seconds < 10:
        return f"{seconds:.1f} s"
    whole = int(seconds)
    if whole < 60:
        return f"{whole} s"
    if whole < 3600:
        return f"{whole // 60} min {whole % 60:02d} s"
    return f"{whole // 3600} h {whole % 3600 // 60:02d} min"


def user_label(user) -> str:
    """Return who asked for an operation: the full name, the username, or ``system``."""
    if user is None:
        return "system"
    return user.get_full_name() or user.get_username()


def short_user_label(user) -> str:
    """Return who asked for an operation as the tables show it:
    ``Alice A.``, the username without a full name, or ``system``."""
    if user is None:
        return "system"
    first, last = user.first_name.strip(), user.last_name.strip()
    if first and last:
        return f"{first} {last[0]}."
    return first or user.get_username()


def operation_user_label(operation: Operation) -> str:
    """Return ``short_user_label`` of who asked for ``operation``, with the API token it went
    through: ``Alice A. via API token claude``."""
    label = short_user_label(operation.user)
    if operation.api_token_name:
        return f"{label} via API token {operation.api_token_name}"
    return label


def _name(current, kept: str) -> str:
    """Return the name of a lab, host or image; ``kept`` with ``(deleted)`` once it is gone."""
    if current is not None:
        return current
    return f"{kept} (deleted)" if kept else "(deleted)"


def target(operation: Operation) -> tuple[str, str]:
    """Return the icon and the name of what ``operation`` is about (Activity page).

    A lab, host or image deleted since keeps the name the operation stored, marked
    ``(deleted)``.
    """
    if operation.lab_id is not None or operation.lab_name:
        return "flask", _name(operation.lab.name if operation.lab_id else None, operation.lab_name)
    host = None
    if operation.host_id is not None or operation.host_name:
        host = _name(operation.host.name if operation.host_id else None, operation.host_name)
    if operation.image_id is not None or operation.image_reference:
        current = operation.image.reference if operation.image_id else None
        if current is None and operation.kind == Operation.Kind.IMAGE_BUILD:
            current = operation.image_reference  # the image of a build that did not end yet
        name = _name(current, operation.image_reference)
        return "layers", f"{name} → {host}" if host else name
    if host is not None:
        return "server", host
    if operation.kind.startswith("lab_") or operation.kind.startswith("node_"):
        return "flask", "deleted lab"
    filename = (operation.options or {}).get("filename")
    if operation.kind == Operation.Kind.IMAGE_UPLOAD and filename:
        # An upload that made no image (refused archive): the file it was about.
        return "layers", str(filename)
    return "history", "NetStudio"


def lab_operations(lab) -> QuerySet[Operation]:
    """Return the operations of ``lab``, newest first, for its Activity tab."""
    return (
        Operation.objects.filter(lab=lab)
        .exclude(kind__in=READ_KINDS)
        .select_related("user")
        .order_by("-created_at", "-id")
    )


def activity(filters: dict[str, Any], now: datetime | None = None) -> QuerySet[Operation]:
    """Return the operations of the admin Activity page that match ``filters``, newest first.

    ``filters``: ``q`` (lab, host or image name, or user), ``target`` (``lab``, ``host``,
    ``image``), ``kind``, ``result`` (``success``, ``failed`` with the partly failed ones,
    ``running``, ``cancelled``),
    ``user`` (an id, or ``system``) and ``period`` (``7``, ``30`` days or ``all``).
    """
    operations = Operation.objects.exclude(kind__in=READ_KINDS).select_related(
        "user", "lab", "host", "image"
    )
    search = (filters.get("q") or "").strip()
    if search:
        operations = operations.filter(
            Q(lab_name__icontains=search)
            | Q(host_name__icontains=search)
            | Q(image_reference__icontains=search)
            | Q(lab__name__icontains=search)
            | Q(host__name__icontains=search)
            | Q(image__reference__icontains=search)
            | Q(user__username__icontains=search)
            | Q(user__first_name__icontains=search)
            | Q(user__last_name__icontains=search)
            | Q(summary__icontains=search)
        )
    kind = filters.get("target")
    has_lab = Q(lab__isnull=False) | ~Q(lab_name="")
    has_image = Q(image__isnull=False) | ~Q(image_reference="")
    if kind == "lab":
        operations = operations.filter(has_lab | Q(kind__startswith="lab_"))
    elif kind == "host":
        operations = operations.filter(Q(host__isnull=False) | ~Q(host_name="")).exclude(
            has_lab | has_image
        )
    elif kind == "image":
        operations = operations.filter(has_image)
    if filters.get("kind") in Operation.Kind.values:
        operations = operations.filter(kind=filters["kind"])
    result = _RESULT_FILTERS.get(filters.get("result") or "")
    if result is not None:
        operations = operations.filter(result)
    user = filters.get("user") or ""
    if user == "system":
        operations = operations.filter(user__isnull=True)
    elif user.isdigit():
        operations = operations.filter(user_id=int(user))
    period = filters.get("period") or DEFAULT_PERIOD
    if period.isdigit():
        since = (now or timezone.now()) - timedelta(days=int(period))
        operations = operations.filter(created_at__gte=since)
    return operations.order_by("-created_at", "-id")
