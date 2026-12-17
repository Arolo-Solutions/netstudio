"""Fake host scenario of the volumes and the lab deletion.

``tests/fakedaemon/lab-volumes.yaml`` plays the host of a one-app lab with two volumes: the
start creates them, Clear and a topology save that removes one each queue a ``volumes.remove``
job, and a deletion asked while the host is offline runs when the daemon comes back. Tagged
``e2e``: ``make e2e-fake``.
"""

import threading
from pathlib import Path

from django.conf import settings
from django.test import override_settings, tag
from django.utils import timezone

from apps.hosts.models import Host
from apps.labs.models import Lab, NodeVolume
from apps.labs.services.topology import lab_payload, save_topology
from apps.labs.tests.topology_data import node, payload
from apps.operations.models import Job, Operation
from apps.operations.services import clear_volume, delete_lab, start_lab, stop_lab
from apps.operations.tests.test_e2e_labs import TIMEOUT, FakeHostTestCase

SCENARIO = Path(settings.BASE_DIR) / "tests" / "fakedaemon" / "lab-volumes.yaml"


@tag("e2e")
class LabVolumesTests(FakeHostTestCase):
    """Clear, removal on save and deletion with the host offline, against a fake host."""

    scenario = SCENARIO

    def setUp(self) -> None:
        """The lab holds one app with two volumes; the test knows when the daemon goes quiet."""
        super().setUp()
        self.quiet = threading.Event()
        self.daemon.on_step = lambda name, _options: name == "sleep" and self.quiet.set()
        volumes = [
            {"id": "new-2", "name": "data", "path": "/data"},
            {"id": "new-3", "name": "logs", "path": "/logs"},
        ]
        app = node("new-1", "app1", "linux", volumes=volumes)
        save_topology(self.lab, payload([app]), self.user, self.lab.topology_version)
        self.lab.refresh_from_db()

    def volume(self, name: str) -> NodeVolume:
        """Return the volume ``name`` of the lab."""
        return NodeVolume.objects.get(lab=self.lab, name=name)

    @override_settings(NETSTUDIO_PUBLIC_URL="http://127.0.0.1")
    def test_volumes(self) -> None:
        """Start, stop, clear, remove on save, delete while offline."""
        lab = self.finish(start_lab(self.lab, self.user))
        self.assertEqual(lab.state, Lab.State.RUNNING)
        data, logs = self.volume("data"), self.volume("logs")
        self.assertIsNotNone(data.created_on_host_at)
        lab = self.finish(stop_lab(lab, self.user))
        self.assertEqual(lab.state, Lab.State.STOPPED)

        # Clear: one volumes.remove job; the volume shows 0 bytes until the next start.
        operation = clear_volume(data, self.user)
        self.finish(operation)
        job = operation.jobs.get()
        self.assertEqual(job.type, Job.Type.VOLUMES_REMOVE)
        self.assertEqual(job.payload, {"volumes": [{"docker_name": data.docker_name}]})
        data.refresh_from_db()
        self.assertEqual((data.status, data.size_bytes), (NodeVolume.Status.CLEAR_PENDING, 0))
        self.assertIn(f"docker volume rm {data.docker_name}", operation.log)

        # Removing logs from the topology: one volumes.remove job, then the row goes.
        stored = lab_payload(lab)
        stored["nodes"][0]["volumes"] = [
            item for item in stored["nodes"][0]["volumes"] if item["name"] != "logs"
        ]
        save_topology(lab, stored, self.user, lab.topology_version)
        operation = Operation.objects.get(kind=Operation.Kind.VOLUME_REMOVE)
        self.finish(operation)
        self.assertEqual(
            operation.jobs.get().payload["volumes"], [{"docker_name": logs.docker_name}]
        )
        self.assertFalse(NodeVolume.objects.filter(pk=logs.pk).exists())

        # The daemon goes quiet: the host is offline; the deletion is accepted and waits.
        self.assertTrue(self.quiet.wait(TIMEOUT), "the daemon never went quiet")
        Host.objects.filter(pk=self.host.pk).update(
            status=Host.Status.OFFLINE, last_seen_at=timezone.now() - timezone.timedelta(minutes=5)
        )
        operation = delete_lab(lab, self.user)
        self.assertEqual(operation.status, Operation.Status.QUEUED)
        self.assertEqual(self.host_status(), Host.Status.OFFLINE)
        self.assertTrue(Lab.objects.filter(pk=lab.pk).exists())

        # The daemon is back: the deletion runs, the lab is gone.
        self.wait_for(lambda: self.host_status() == Host.Status.ONLINE, "the host back online")
        self.wait_for(lambda: not Lab.objects.filter(pk=lab.pk).exists(), "the lab deleted")
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.SUCCEEDED)
        self.assertEqual(
            list(operation.jobs.order_by("sequence").values_list("type", flat=True)),
            [Job.Type.LAB_DESTROY, Job.Type.VOLUMES_REMOVE],
        )
        self.assertEqual(operation.summary, "Lab dc-fabric deleted.")
        self.assertFalse(NodeVolume.objects.filter(pk=data.pk).exists())
