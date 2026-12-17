"""Replay the daemon API contract fixtures of ``tests/contract/`` against Django.

The format is described in ``tests/contract/README.md``. ``make contract`` runs this module.
"""

import copy
import json
import re
import tempfile
from pathlib import Path
from typing import Any
from unittest import mock

from django.conf import settings
from django.test import TestCase, override_settings

from apps.accounts.models import User
from apps.accounts.roles import Role
from apps.catalog.models import Image, Template
from apps.catalog.tests.helpers import make_template
from apps.daemonapi.tests.helpers import write_archive
from apps.hosts.models import EnrollmentToken, Host
from apps.hosts.models.enrollment_token import TOKEN_LIFETIME
from apps.hosts.services import hash_secret, revoke_daemon
from apps.hosts.tests.helpers import make_host, make_user
from apps.labs.models import Lab, Node
from apps.labs.tests.helpers import make_node
from apps.operations.handlers import _handlers
from apps.operations.models import Operation
from apps.operations.services import create_operation, remove_image, send_image
from apps.operations.services.unfinished_moves import refuse_volume_job
from apps.terminals.models import TerminalSession
from apps.terminals.services.sessions import add_input, open_session, request_close

CONTRACT_DIR = Path(settings.BASE_DIR) / "tests" / "contract"
_PLACEHOLDER = re.compile(r"\$\{(\w+)\}")
_MISSING = object()


def scenarios() -> list[Path]:
    """Return the fixture files, sorted."""
    return sorted(CONTRACT_DIR.glob("*.json"))


def substitute(value: Any, variables: dict[str, Any]) -> Any:
    """Replace the ``${name}`` placeholders of ``value`` (a whole ``${name}`` keeps the type)."""
    if isinstance(value, str):
        whole = _PLACEHOLDER.fullmatch(value)
        if whole:
            return variables[whole.group(1)]
        return _PLACEHOLDER.sub(lambda match: str(variables[match.group(1)]), value)
    if isinstance(value, list):
        return [substitute(item, variables) for item in value]
    if isinstance(value, dict):
        return {key: substitute(item, variables) for key, item in value.items()}
    return value


def _child(value: Any, part: str) -> Any:
    """Return the item ``part`` of a dict, or of a list when ``part`` is an index."""
    if isinstance(value, dict):
        return value.get(part, _MISSING)
    if isinstance(value, list) and part.isdigit() and int(part) < len(value):
        return value[int(part)]
    return _MISSING


def lookup(data: dict[str, Any], path: str) -> Any:
    """Return the value at dotted ``path`` in ``data`` (``images.0.id``), or ``_MISSING``."""
    value: Any = data
    for part in path.split("."):
        value = _child(value, part)
        if value is _MISSING:
            return _MISSING
    return value


def drop(data: dict[str, Any], path: str) -> None:
    """Remove the value at dotted ``path`` from ``data`` when it is there."""
    *parents, last = path.split(".")
    for part in parents:
        data = _child(data, part)
        if data is _MISSING:
            return
    if isinstance(data, dict):
        data.pop(last, None)


def has_type(value: Any, kind: str) -> bool:
    """Return True when ``value`` is of the contract type ``kind``."""
    if kind == "string":
        return isinstance(value, str) and value != ""
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    return kind == "any"


def queue_build(host: Host, step: dict[str, Any]):
    """An administrator builds an image: a source already scanned at
    ``commit``, the vendor file ``vendor_name`` uploaded with ``vendor_size`` bytes, the recipe
    exported as a fixed archive of ``recipe_size`` bytes, the job queued."""
    from apps.catalog.images.services import build as builds
    from apps.catalog.images.services import upload as uploads
    from apps.catalog.models import BuildSource, ImageUpload

    user = make_user("contract-admin")
    source = BuildSource.objects.create(
        name="vrnetlab",
        url="https://git.example.com/lab/vrnetlab.git",
        ref="arolo/patched",
        commit=step["commit"],
        recipes=[step["recipe"]],
    )
    vendor = uploads.new_upload(
        step["vendor_name"], step["vendor_size"], user, ImageUpload.Purpose.VENDOR_FILE
    )
    uploads.temp_file(vendor).write_bytes(b"v" * step["vendor_size"])
    vendor.received_bytes = vendor.size_bytes
    vendor.status = ImageUpload.Status.VERIFYING
    vendor.save()
    uploads.run_verify(vendor.pk)
    vendor.refresh_from_db()

    def export(_source, _commit, destination: Path) -> int:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"\0" * step["recipe_size"])
        return step["recipe_size"]

    host.refresh_from_db()
    with mock.patch("apps.catalog.images.tasks.prepare_build.delay"):
        build = builds.start_build(
            source=source,
            recipe_path=step["recipe"],
            vendor_upload=vendor,
            version=step["version"],
            disk_filename=step["disk_name"],
            target_reference=step["target_reference"],
            host=host,
            user=user,
        )
    with mock.patch.object(builds, "export_recipes", export):
        builds.run_prepare(build.pk)
    build.refresh_from_db()
    return build


def _moving_lab(host: Host):
    """Lab ``atlantic``, never started, with one app volume already on ``host``."""
    from django.utils import timezone

    from apps.labs.models import NodeVolume
    from apps.labs.tests.helpers import make_lab

    # The scenarios share one database: the user and the template of the first one are kept.
    user = User.objects.filter(username="mover").first() or make_user("mover", Role.ADMINISTRATOR)
    lab = make_lab(user, host, name="atlantic")
    template = Template.objects.filter(name="Contract app").first() or make_template(
        "Contract app",
        Template.Category.APP,
        Template.Kind.LINUX,
        "postgres:18-alpine",
        port_forwards=(),
    )
    node = make_node(lab, template, "atlantic-db")
    volume = NodeVolume.objects.create(lab=lab, node=node, name="data", path="/data")
    NodeVolume.objects.filter(pk=volume.pk).update(
        docker_name=f"netstudio-{lab.pk}-{volume.pk}", created_on_host_at=timezone.now()
    )
    return lab, user


def _online(name: str) -> Host:
    """Another online host."""
    from apps.hosts.tests.helpers import enroll

    other = make_host(name)
    enroll(other)
    Host.objects.filter(pk=other.pk).update(daemon_job_types=["volume.export", "volume.import"])
    return other


def _move_operation(source: Host, target: Host, size: int = 0, sha256: str = "") -> Operation:
    """The jobs of a move of ``atlantic`` from ``source`` to ``target``, as the daemons get them.

    The move itself comes with an add-on package: the contract only needs its two volume jobs.
    """
    from apps.labs.services import volume_archives as archives
    from apps.operations.models import Job

    lab, user = _moving_lab(source)
    volume = lab.volumes.get()
    operation = create_operation(Operation.Kind.LAB_MOVE, host=source, lab=lab, user=user)
    archive = archives.new_archive(operation, volume, source, target)
    payload = {"volume": volume.docker_name, "archive_id": archive.pk}
    Job.objects.create(
        operation=operation, host=source, type=Job.Type.VOLUME_EXPORT, payload=payload, sequence=0
    )
    Job.objects.create(
        operation=operation,
        host=target,
        type=Job.Type.VOLUME_IMPORT,
        payload={
            **payload,
            "lab_id": lab.pk,
            "volume_id": volume.pk,
            "size_bytes": size,
            "sha256": sha256,
        },
        sequence=1,
    )
    return operation


def move_lab_from_host(host: Host) -> Operation:
    """``atlantic`` moves from ``host`` to another host."""
    return _move_operation(host, _online("contract-target"))


def move_lab_to_host(host: Host, data: bytes) -> Operation:
    """``atlantic`` moves from another host to ``host``; that host already sent ``data``."""
    import hashlib
    import io

    from apps.labs.models import VolumeArchive
    from apps.labs.services import volume_archives as archives
    from apps.operations.models import Job
    from apps.operations.services import claim_job, finish_job

    source = _online("contract-source")
    sha256 = hashlib.sha256(data).hexdigest()
    operation = _move_operation(source, host, len(data), sha256)
    export = operation.jobs.get(type=Job.Type.VOLUME_EXPORT)
    archive = VolumeArchive.objects.get(pk=export.payload["archive_id"])
    archive, _ = archives.start_upload(archive, len(data))
    archives.write_chunk(archive.pk, 0, len(data), io.BytesIO(data))
    claim_job(source, export.pk)
    result = {"size_bytes": len(data), "sha256": sha256, "files": 4}
    finish_job(source, export.pk, Job.Status.SUCCEEDED, result)
    return operation


def open_terminal(host: Host, step: dict[str, Any]) -> TerminalSession:
    """Open a terminal on node ``node`` (SR Linux, login ``admin / NokiaSrl1!`` from its
    template hint) of a running lab ``lab`` of ``host``, as its owner."""
    host.refresh_from_db()
    owner = make_user("terminal-owner", Role.LAB_USER)
    template = make_template(credentials_hint="admin / NokiaSrl1!")
    lab = Lab.objects.create(name=step["lab"], owner=owner, host=host, state=Lab.State.RUNNING)
    node = make_node(
        lab,
        template,
        step["node"],
        mgmt_ipv4=step["address"],
        container_id="c-" + step["node"],
        runtime_state=Node.RuntimeState.RUNNING,
    )
    return open_session(lab, node, owner)


class ContractTests(TestCase):
    """Each fixture file runs as a sub-test, from a clean database."""

    def setUp(self) -> None:
        """Without the add-on package, Core refuses the result of the volume jobs of a move: the
        contract is about the exchange, so these results are accepted here."""
        patcher = mock.patch.dict(_handlers)
        patcher.start()
        self.addCleanup(patcher.stop)
        for job_type in ("volume.export", "volume.import"):
            if _handlers.get(job_type) is refuse_volume_job:
                del _handlers[job_type]

    def test_fixtures_exist(self) -> None:
        """The contract has fixtures to replay."""
        self.assertTrue(scenarios(), f"No fixture in {CONTRACT_DIR}")

    def test_scenarios(self) -> None:
        """Every scenario gives the recorded responses."""
        for path in scenarios():
            with (
                self.subTest(scenario=path.name),
                tempfile.TemporaryDirectory() as store,
                override_settings(IMAGE_STORE=Path(store)),
            ):
                try:
                    self.run_scenario(json.loads(path.read_text()))
                finally:
                    Operation.objects.all().delete()
                    Lab.objects.all().delete()
                    Host.objects.all().delete()
                    Image.objects.all().delete()

    # Scenario steps.

    def run_scenario(self, scenario: dict[str, Any]) -> None:
        """Set the scenario up, then run its steps in order."""
        variables = dict(scenario.get("vars", {}))
        setup = substitute(scenario.get("setup", {}), variables)
        host = make_host(setup["host"]) if "host" in setup else None
        if "enrollment_token" in setup:
            EnrollmentToken.objects.create(
                host=host,
                token_hash=hash_secret(setup["enrollment_token"]),
                expires_at=host.created_at + TOKEN_LIFETIME,
            )
        for step in scenario["steps"]:
            with self.subTest(step=step["name"]):
                if "server" in step:
                    self.server_step(step, host, variables)
                else:
                    self.call_step(step, variables)

    def server_step(self, step: dict[str, Any], host: Host, variables: dict[str, Any]) -> None:
        """Act on the server between two calls."""
        step = substitute(step, variables)
        if step["server"] == "add_image":
            repository, _, tag = step["reference"].rpartition(":")
            name = f"{step['image_id']}.tar"
            write_archive(
                Path(settings.IMAGE_STORE) / name,
                step["reference"],
                step["image_id"],
                step.get("layers", []),
            )
            image = Image.objects.create(
                repository=repository,
                tag=tag,
                image_id=step["image_id"],
                size_bytes=(Path(settings.IMAGE_STORE) / name).stat().st_size,
                source=Image.Source.UPLOAD,
                status=Image.Status.READY,
                archive_path=name,
            )
            variables[step["capture"]] = image.pk
        elif step["server"] in ("send_image", "remove_image"):
            host.refresh_from_db()
            action = send_image if step["server"] == "send_image" else remove_image
            operation = action(Image.objects.get(pk=step["image"]), host)
            variables[step["capture"]] = operation.jobs.get().pk
        elif step["server"] == "queue_job":
            operation = create_operation(
                Operation.Kind.HOST_CHECK,
                host=host,
                jobs=[(step["type"], step.get("payload", {}))],
            )
            variables[step["capture"]] = operation.jobs.get().pk
        elif step["server"] == "queue_build":
            build = queue_build(host, step)
            variables[step["capture"]] = build.operation.jobs.get().pk
            variables[step["capture_build"]] = build.pk
        elif step["server"] == "open_terminal":
            session = open_terminal(host, step)
            variables[step["capture"]] = session.operation.jobs.get().pk
            variables[step["capture_session"]] = session.pk
        elif step["server"] == "terminal_input":
            add_input(TerminalSession.objects.get(pk=step["session"]), step["data"].encode())
        elif step["server"] == "terminal_close":
            request_close(TerminalSession.objects.get(pk=step["session"]), "closed by the user")
        elif step["server"] in ("move_lab_from_host", "move_lab_to_host"):
            host.refresh_from_db()
            if step["server"] == "move_lab_from_host":
                operation = move_lab_from_host(host)
                job_type = "volume.export"
            else:
                operation = move_lab_to_host(host, step["data"].encode())
                job_type = "volume.import"
            job = operation.jobs.get(type=job_type)
            variables[step["capture"]] = job.pk
            variables[step["capture_archive"]] = job.payload["archive_id"]
        elif step["server"] == "revoke_daemon":
            host.refresh_from_db()
            revoke_daemon(host)
        else:
            self.fail(f"Unknown server step {step['server']}")

    def call_step(self, step: dict[str, Any], variables: dict[str, Any]) -> None:
        """Send the request of ``step`` (with its ``settings``) and check the response."""
        with override_settings(**step.get("settings", {})):
            self._call(step, variables)

    def _call(self, step: dict[str, Any], variables: dict[str, Any]) -> None:
        """Send the request of ``step`` and compare the response with the recording."""
        request = substitute(step["request"], variables)
        headers = {
            key: value for key, value in request.get("headers", {}).items() if key != "Content-Type"
        }
        body = request.get("body")
        data = body if isinstance(body, str) else json.dumps(body) if body is not None else ""
        response = self.client.generic(
            request["method"],
            request["path"],
            data=data,
            content_type=request.get("headers", {}).get("Content-Type", "application/json"),
            headers=headers,
        )
        expected = step["response"]
        dynamic = step.get("dynamic", {})
        content = b"".join(response.streaming_content) if response.streaming else response.content
        if "body_length" in expected:
            self.assertEqual(response.status_code, expected["status"])
            self.assertEqual(len(content), expected["body_length"])
            content = b""
        got_body = json.loads(content) if content else None
        got = {"body": got_body, "headers": dict(response.headers)}
        self.assertEqual(response.status_code, expected["status"], got_body)

        for name, value in expected.get("headers", {}).items():
            self.assertIn(name, response.headers)
            if f"headers.{name}" not in dynamic:
                self.assertEqual(response.headers[name].split(";")[0], value, name)

        for path, kind in dynamic.items():
            if path.startswith("body."):
                value = lookup(got, path)
                self.assertTrue(has_type(value, kind), f"{path} is {value!r}, not {kind}")
            elif path.startswith("headers."):
                self.assertTrue(has_type(response.headers.get(path[8:]), kind), path)

        if "body" not in expected:
            self.assertIsNone(got_body)
        else:
            want = copy.deepcopy(expected["body"])
            have = copy.deepcopy(got_body)
            for path in dynamic:
                if path.startswith("body."):
                    drop(want, path[5:])
                    drop(have, path[5:])
            self.assertEqual(have, want)

        for name, path in step.get("capture", {}).items():
            variables[name] = lookup(got, path)
