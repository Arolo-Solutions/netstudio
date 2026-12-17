"""Volumes and lab deletion: services, ``volumes.remove`` results, inventory."""

import json
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.test import override_settings

from apps.accounts.roles import Role
from apps.daemonapi.services import receive_inventory
from apps.hosts.models import Host, OrphanVolume
from apps.labs.models import Lab, LabShare, NodeConfig, NodeVolume
from apps.labs.services.topology import lab_payload, save_topology
from apps.labs.tests.helpers import make_user
from apps.labs.tests.topology_data import node, payload
from apps.operations.models import Job, Operation
from apps.operations.services import (
    LabActionRefused,
    LabBusy,
    VolumeActionRefused,
    clear_volume,
    delete_lab,
    force_stop_lab,
    remove_orphan_volume,
    start_lab,
    stop_lab,
)
from apps.operations.tests.test_labs import LabTestCase, job_of, nodes_result, run_job

RUNNING = "running"


def app_lab() -> dict:
    """A router and an app with two volumes, all new."""
    volumes = [
        {"id": "new-3", "name": "data", "path": "/data"},
        {"id": "new-4", "name": "logs", "path": "/logs"},
    ]
    return payload(
        [node("new-1", "spine1"), node("new-2", "app1", "linux", volumes=volumes)],
    )


def removed(*names: str, status: str = "removed") -> dict:
    """Return a ``volumes.remove`` result with every volume in ``status``."""
    return {"volumes": [{"docker_name": name, "status": status} for name in names]}


class VolumeTestCase(LabTestCase):
    """The lab of ``LabTestCase`` with an app and two volumes, started once and stopped."""

    def setUp(self) -> None:
        """Replace the topology with ``app_lab``, deploy it (volumes created), stop it."""
        super().setUp()
        save_topology(self.lab, app_lab(), self.user, self.lab.topology_version)
        self.lab.refresh_from_db()
        self.data = self.lab.volumes.get(name="data")
        self.logs = self.lab.volumes.get(name="logs")
        self.deploy_and_stop()

    def deploy_and_stop(self) -> None:
        """Start the lab (the deploy creates both volumes), then stop it with destroy."""
        operation = start_lab(self.lab, self.user)
        for job in operation.jobs.order_by("sequence"):
            result = {"images": []}
            if job.type == Job.Type.LAB_DEPLOY:
                created = [
                    {"id": item["id"], "docker_name": item["docker_name"], "status": "created"}
                    for item in job.payload["volumes"]
                ]
                result = {**nodes_result(self.lab), "volumes": created}
            elif job.type == Job.Type.LAB_INSPECT:
                result = nodes_result(self.lab)
            elif job.type == Job.Type.VOLUMES_REMOVE:
                names = [item["docker_name"] for item in job.payload["volumes"]]
                result = removed(*names)
            run_job(job, result)
        self.lab.refresh_from_db()
        operation = stop_lab(self.lab, self.user)
        for job in operation.jobs.all():
            run_job(job, {"ok": True, "leftovers": []})
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPED)

    def payload_names(self, job: Job) -> list[str]:
        """Return the docker names of a ``volumes.remove`` payload."""
        return [item["docker_name"] for item in job.payload["volumes"]]


class ClearTests(VolumeTestCase):
    """``clear_volume`` (Clear)."""

    def test_clear(self) -> None:
        """One ``volumes.remove`` job; size 0 once done; the next deploy recreates it empty."""
        operation = clear_volume(self.data, self.user)
        self.assertEqual(operation.kind, Operation.Kind.VOLUME_CLEAR)
        self.assertEqual(operation.lab, self.lab)
        job = operation.jobs.get()
        self.assertEqual(job.type, Job.Type.VOLUMES_REMOVE)
        self.assertEqual(job.payload, {"volumes": [{"docker_name": self.data.docker_name}]})
        self.data.refresh_from_db()
        self.assertEqual(self.data.status, NodeVolume.Status.CLEAR_PENDING)

        NodeVolume.objects.filter(pk=self.data.pk).update(size_bytes=1400)
        run_job(job, removed(self.data.docker_name))
        operation.refresh_from_db()
        self.data.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertEqual((self.data.status, self.data.size_bytes), ("clear_pending", 0))
        self.assertIn(f"Removed from the host: {self.data.docker_name}.", operation.log)

        start = start_lab(self.lab, self.user)
        deploy = job_of(start, Job.Type.LAB_DEPLOY)
        recreate = {item["docker_name"]: item["recreate"] for item in deploy.payload["volumes"]}
        self.assertEqual(recreate, {self.data.docker_name: True, self.logs.docker_name: False})

    def test_refusals(self) -> None:
        """Not while running, not twice, not before it exists, not read-only, not while busy."""
        with self.assertRaises(PermissionDenied):
            clear_volume(self.data, make_user("bob"))
        clear_volume(self.data, self.user)
        with self.assertRaises(LabBusy):
            clear_volume(self.logs, self.user)
        Operation.objects.filter(lab=self.lab).update(status=Operation.Status.SUCCEEDED)
        with self.assertRaisesMessage(VolumeActionRefused, "already cleared"):
            clear_volume(self.data, self.user)
        NodeVolume.objects.filter(pk=self.logs.pk).update(created_on_host_at=None)
        with self.assertRaisesMessage(VolumeActionRefused, "nothing to clear"):
            clear_volume(self.logs, self.user)
        start_lab(self.lab, self.user)
        Operation.objects.filter(lab=self.lab).update(status=Operation.Status.SUCCEEDED)
        with self.assertRaisesMessage(LabActionRefused, "cannot clear app1:data"):
            clear_volume(self.data, self.user)

    def test_failed_clear_keeps_clear_pending(self) -> None:
        """The volume stays ``clear_pending``: the next deploy recreates it empty anyway."""
        operation = clear_volume(self.data, self.user)
        run_job(operation.jobs.get(), {}, error="docker unreachable")
        self.data.refresh_from_db()
        self.assertEqual(self.data.status, NodeVolume.Status.CLEAR_PENDING)


class RemovalOnSaveTests(VolumeTestCase):
    """A save that removes volumes queues ``volume_remove``."""

    def save_without(self, *volumes: NodeVolume) -> None:
        """Save the stored topology without ``volumes``."""
        data = lab_payload(self.lab)
        ids = {volume.pk for volume in volumes}
        for item in data["nodes"]:
            item["volumes"] = [volume for volume in item["volumes"] if volume["id"] not in ids]
        save_topology(self.lab, data, self.user, self.lab.topology_version)

    def test_removed_volume(self) -> None:
        """One job for the removed volume; its row goes when the daemon removed it."""
        self.save_without(self.logs)
        operation = Operation.objects.get(lab=self.lab, kind=Operation.Kind.VOLUME_REMOVE)
        job = operation.jobs.get()
        self.assertEqual(self.payload_names(job), [self.logs.docker_name])
        self.assertEqual(operation.options, {"volumes": [self.logs.docker_name]})
        run_job(job, removed(self.logs.docker_name, status="absent"))
        self.assertFalse(NodeVolume.objects.filter(pk=self.logs.pk).exists())
        self.assertTrue(NodeVolume.objects.filter(pk=self.data.pk).exists())

    def test_deleted_node(self) -> None:
        """Deleting the app removes both its volumes from the host."""
        data = lab_payload(self.lab)
        data["nodes"] = [item for item in data["nodes"] if item["name"] != "app1"]
        save_topology(self.lab, data, self.user, self.lab.topology_version)
        job = Job.objects.get(operation__kind=Operation.Kind.VOLUME_REMOVE)
        names = {self.data.docker_name, self.logs.docker_name}
        self.assertEqual(set(self.payload_names(job)), names)
        run_job(job, removed(*names))
        self.assertFalse(self.lab.volumes.exists())

    def test_busy_lab_waits_for_the_start(self) -> None:
        """While another operation runs, the removal waits; the next start does it first."""
        clear_volume(self.data, self.user)
        self.save_without(self.logs)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.VOLUME_REMOVE).exists())
        self.logs.refresh_from_db()
        self.assertEqual(self.logs.status, NodeVolume.Status.REMOVE_PENDING)
        Operation.objects.filter(lab=self.lab).update(status=Operation.Status.SUCCEEDED)
        start = start_lab(self.lab, self.user)
        first = start.jobs.order_by("sequence").first()
        self.assertEqual(first.type, Job.Type.VOLUMES_REMOVE)
        self.assertEqual(self.payload_names(first), [self.logs.docker_name])
        deploy = job_of(start, Job.Type.LAB_DEPLOY)
        self.assertNotIn(self.logs.docker_name, json.dumps(deploy.payload["volumes"]))

    def test_volume_in_use_is_kept(self) -> None:
        """A volume the daemon could not remove keeps its row; the log says why."""
        self.save_without(self.logs)
        job = Job.objects.get(operation__kind=Operation.Kind.VOLUME_REMOVE)
        result = {
            "volumes": [
                {"docker_name": self.logs.docker_name, "status": "in_use", "error": "in use"}
            ]
        }
        run_job(job, result, error="volume in use: in use")
        self.logs.refresh_from_db()
        self.assertEqual(self.logs.status, NodeVolume.Status.REMOVE_PENDING)
        self.assertIn(
            f"Volume {self.logs.docker_name} not removed (in use): in use", job.operation.log
        )


@override_settings(NODE_CONFIG_ROOT=tempfile.mkdtemp(prefix="netstudio-test-configs-"))
class DeleteTests(VolumeTestCase):
    """``delete_lab``."""

    def test_delete_stopped_lab(self) -> None:
        """Destroy and volume removal first; then the lab and its files go, the activity stays."""
        app = self.lab.nodes.get(name="app1")
        config = NodeConfig(node=app, version=1, sha256="0" * 64, origin="upload")
        config.file.save("app1.tar", ContentFile(b"tar"), save=False)
        config.save()
        path = Path(config.file.path)
        operation = delete_lab(self.lab, self.user)
        self.assertEqual(operation.kind, Operation.Kind.LAB_DELETE)
        jobs = list(operation.jobs.order_by("sequence"))
        self.assertEqual([job.type for job in jobs], ["lab.destroy", "volumes.remove"])
        self.assertEqual(jobs[0].payload, {"name": "dc-fabric"})
        names = {self.data.docker_name, self.logs.docker_name}
        self.assertEqual(set(self.payload_names(jobs[1])), names)
        self.assertEqual(operation.options["lab_name"], "dc-fabric")

        run_job(jobs[0], {"ok": True, "leftovers": []})
        self.assertTrue(Lab.objects.filter(pk=self.lab.pk).exists())
        with self.captureOnCommitCallbacks(execute=True):
            run_job(jobs[1], removed(*names))
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertFalse(Lab.objects.filter(pk=self.lab.pk).exists())
        self.assertFalse(NodeVolume.objects.filter(docker_name__in=names).exists())
        self.assertIsNone(operation.lab_id)
        self.assertEqual(operation.summary, "Lab dc-fabric deleted.")
        self.assertEqual(Operation.objects.filter(kind=Operation.Kind.LAB_START).count(), 1)
        self.assertFalse(path.exists())

    def test_delete_draft_at_once(self) -> None:
        """A draft lab has nothing on its host: deleted at once, the operation succeeded."""
        lab = Lab.objects.create(name="draft-lab", host=self.host, owner=self.user)
        lab_id = lab.pk
        with self.assertLogs("apps.operations.services.volumes", "INFO") as logs:
            operation = delete_lab(lab, self.user)
        self.assertIn(f"Lab {lab_id} (draft-lab): deletion queued", "\n".join(logs.output))
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertFalse(operation.jobs.exists())
        self.assertFalse(Lab.objects.filter(pk=lab_id).exists())

    def test_refusals(self) -> None:
        """Not a running lab, not while busy, not read-only."""
        with self.assertRaises(PermissionDenied):
            delete_lab(self.lab, make_user("bob"))
        writer = make_user("writer")
        LabShare.objects.create(lab=self.lab, user=writer, access=LabShare.Access.WRITE)
        with self.assertRaisesMessage(PermissionDenied, "Admin access to the lab is needed."):
            delete_lab(self.lab, writer)
        clear_volume(self.data, self.user)
        with self.assertRaises(LabBusy):
            delete_lab(self.lab, self.user)
        Operation.objects.filter(lab=self.lab).update(status=Operation.Status.SUCCEEDED)
        start_lab(self.lab, self.user)
        with self.assertRaisesMessage(LabActionRefused, "deploying: cannot delete it"):
            delete_lab(self.lab, self.user)

    def test_admin_share_deletes(self) -> None:
        """An admin share (not the owner) may delete the lab."""
        admin = make_user("carol")
        LabShare.objects.create(lab=self.lab, user=admin, access=LabShare.Access.ADMIN)
        operation = delete_lab(self.lab, admin)
        self.assertEqual(operation.kind, Operation.Kind.LAB_DELETE)

    def test_failed_deletion_keeps_the_lab(self) -> None:
        """A volume in use fails the deletion: the lab stays, the start is refused meanwhile."""
        operation = delete_lab(self.lab, self.user)
        with self.assertRaises(LabBusy):
            start_lab(self.lab, self.user)
        destroy, remove = operation.jobs.order_by("sequence")
        run_job(destroy, {"ok": True, "leftovers": []})
        result = {
            "volumes": [
                {"docker_name": self.data.docker_name, "status": "removed"},
                {"docker_name": self.logs.docker_name, "status": "in_use", "error": "busy"},
            ]
        }
        run_job(remove, result, error="volume in use: busy")
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.FAILED)
        self.assertTrue(Lab.objects.filter(pk=self.lab.pk).exists())
        self.assertIn("was not deleted", operation.log)

    def test_host_offline(self) -> None:
        """The deletion is queued while the host is offline: the jobs wait for the daemon."""
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        operation = delete_lab(self.lab, self.user)
        self.assertEqual(operation.status, Operation.Status.QUEUED)
        self.assertEqual(operation.jobs.count(), 2)

    def _force_stopped_offline(self) -> Operation:
        """Force stop the lab while its host is offline: the cleanup waits for the daemon."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        self.lab.refresh_from_db()
        Host.objects.filter(pk=self.host.pk).update(status=Host.Status.OFFLINE)
        self.lab.host.refresh_from_db()
        return force_stop_lab(self.lab, self.user)

    def test_replaces_a_waiting_force_stop(self) -> None:
        """A force stop waiting for its offline host no longer blocks the deletion: it is
        cancelled and the deletion destroys the lab when the daemon is back."""
        stop = self._force_stopped_offline()
        operation = delete_lab(self.lab, self.user)
        stop.refresh_from_db()
        self.assertEqual(stop.status, Operation.Status.CANCELLED)
        self.assertIn("Replaced by the deletion of dc-fabric.", stop.log)
        self.assertEqual(operation.status, Operation.Status.QUEUED)
        self.assertEqual(operation.jobs.order_by("sequence").first().type, "lab.destroy")

    def test_does_not_replace_a_force_stop_the_daemon_took(self) -> None:
        """A force stop whose job a daemon holds is still waited for."""
        stop = self._force_stopped_offline()
        stop.jobs.update(status=Job.Status.RUNNING)
        with self.assertRaises(LabBusy):
            delete_lab(self.lab, self.user)

    def test_forget_without_the_host(self) -> None:
        """Host offline: ``forget`` deletes the lab at once, sends nothing, names the leftovers;
        a deletion already waiting for the host is replaced too."""
        self._force_stopped_offline()
        waiting = delete_lab(self.lab, self.user)
        lab_id = self.lab.pk
        operation = delete_lab(self.lab, self.user, forget=True)
        waiting.refresh_from_db()
        self.assertEqual(waiting.status, Operation.Status.CANCELLED)
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertFalse(operation.jobs.exists())
        self.assertTrue(operation.options["forgotten"])
        self.assertFalse(Lab.objects.filter(pk=lab_id).exists())
        operation.refresh_from_db()
        self.assertIn("Deleted without", operation.log)
        self.assertIn("Containers clab-dc-fabric-* may be left", operation.log)
        self.assertIn(self.data.docker_name, operation.log)

    def test_forget_refused_while_the_host_is_online(self) -> None:
        """An online host cleans up: ``forget`` is refused."""
        with self.assertRaisesMessage(LabActionRefused, "is online: delete dc-fabric normally"):
            delete_lab(self.lab, self.user, forget=True)


class InventoryTests(VolumeTestCase):
    """Volume sizes and orphan volumes from the daemon inventory."""

    def inventory(self, *volumes: dict) -> None:
        """Send an inventory listing ``volumes``."""
        receive_inventory(
            self.host,
            {"images": [], "labs": [], "containers": [], "volumes": list(volumes), "ports": []},
        )

    def test_sizes_and_orphans(self) -> None:
        """Lab volumes get their size; an unknown labelled volume is an orphan until gone."""
        self.inventory(
            {
                "name": self.data.docker_name,
                "lab_id": self.lab.pk,
                "size_bytes": 1400,
                "ref_count": 0,
            },
            {
                "name": self.logs.docker_name,
                "lab_id": self.lab.pk,
                "size_bytes": -1,
                "ref_count": -1,
            },
            {"name": "netstudio-9-17", "lab_id": 9, "size_bytes": 310, "ref_count": 0},
        )
        self.data.refresh_from_db()
        self.logs.refresh_from_db()
        self.assertEqual(self.data.size_bytes, 1400)
        self.assertIsNotNone(self.data.size_seen_at)
        self.assertIsNone(self.logs.size_bytes)
        orphan = OrphanVolume.objects.get(host=self.host)
        self.assertEqual(
            (orphan.name, orphan.lab_id, orphan.size_bytes), ("netstudio-9-17", 9, 310)
        )
        seen = orphan.seen_at

        self.inventory({"name": "netstudio-9-17", "lab_id": 9, "size_bytes": 320, "ref_count": 1})
        orphan.refresh_from_db()
        self.assertEqual((orphan.size_bytes, orphan.ref_count, orphan.seen_at), (320, 1, seen))
        self.inventory()
        self.assertFalse(OrphanVolume.objects.exists())

    def test_cleared_volume_shows_zero(self) -> None:
        """A cleared volume keeps 0 bytes until the next deploy."""
        operation = clear_volume(self.data, self.user)
        run_job(operation.jobs.get(), removed(self.data.docker_name))
        self.inventory(
            {"name": self.data.docker_name, "lab_id": self.lab.pk, "size_bytes": 99, "ref_count": 0}
        )
        self.data.refresh_from_db()
        self.assertEqual(self.data.size_bytes, 0)

    def test_remove_orphan(self) -> None:
        """An administrator removes an orphan: one job; the row goes once removed."""
        self.inventory({"name": "netstudio-9-17", "lab_id": 9, "size_bytes": 310, "ref_count": 0})
        admin = make_user("root", role=Role.ADMINISTRATOR)
        operation = remove_orphan_volume(self.host, "netstudio-9-17", admin)
        self.assertIsNone(operation.lab)
        self.assertEqual(operation.host, self.host)
        job = operation.jobs.get()
        self.assertEqual(job.payload, {"volumes": [{"docker_name": "netstudio-9-17"}]})
        with self.assertRaisesMessage(VolumeActionRefused, "already queued"):
            remove_orphan_volume(self.host, "netstudio-9-17", admin)
        with self.assertRaisesMessage(VolumeActionRefused, "not an orphan"):
            remove_orphan_volume(self.host, self.data.docker_name, admin)
        run_job(job, removed("netstudio-9-17"))
        self.assertFalse(OrphanVolume.objects.exists())


class ContractTests(VolumeTestCase):
    """``volumes.remove`` payloads have the keys of ``tests/contract/labs.json``."""

    def test_payload_keys(self) -> None:
        """Top-level ``volumes``, each item ``docker_name`` only."""
        path = Path(settings.BASE_DIR) / "tests" / "contract" / "labs.json"
        step = next(
            step
            for step in json.loads(path.read_text())["steps"]
            if step.get("server") == "queue_job" and step["type"] == "volumes.remove"
        )
        job = clear_volume(self.data, self.user).jobs.get()
        self.assertEqual(set(job.payload), set(step["payload"]))
        self.assertEqual(
            {key for item in job.payload["volumes"] for key in item},
            {key for item in step["payload"]["volumes"] for key in item},
        )
