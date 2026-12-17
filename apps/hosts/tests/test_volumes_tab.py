"""Volumes tab of the host page: lab volumes, orphans and their removal."""

import json

from django.contrib.messages import get_messages
from django.test import TestCase
from django.utils import timezone

from apps.hosts.models import OrphanVolume
from apps.hosts.tests.helpers import HTMX, enroll, make_host, make_user
from apps.labs.models import NodeVolume
from apps.labs.services.topology import save_topology
from apps.labs.tests.helpers import make_lab
from apps.labs.tests.topology_data import make_templates, node, payload
from apps.operations.models import Job, Operation

TAB = {**HTMX, "HTTP_HX_TARGET": "tab-content"}


class VolumesTabTests(TestCase):
    """A lab with an app volume on the host, a volume removed from it, an orphan."""

    def setUp(self) -> None:
        """Create the host, the lab, the volumes and an administrator."""
        self.host = make_host()
        enroll(self.host)
        make_templates()
        self.admin = make_user("admin")
        self.client.force_login(self.admin)
        lab = make_lab(self.admin, self.host, name="evpn-fabric")
        volumes = [{"id": "new-2", "name": "data", "path": "/var/lib/collector"}]
        save_topology(lab, payload([node("new-1", "app1", "linux", volumes=volumes)]), None, None)
        self.volume = lab.volumes.get()
        NodeVolume.objects.filter(pk=self.volume.pk).update(
            size_bytes=1400 * 1024 * 1024, created_on_host_at=timezone.now()
        )
        self.orphan = OrphanVolume.objects.create(
            host=self.host,
            name="netstudio-9-17",
            lab_id=9,
            size_bytes=310 * 1024 * 1024,
            ref_count=0,
            seen_at=timezone.now(),
        )
        self.url = f"/hosts/{self.host.pk}/"
        self.remove_url = f"/hosts/{self.host.pk}/volumes/netstudio-9-17/remove"

    def test_tab(self) -> None:
        """Lab volumes with lab, node, path and size; the orphan with Remove; the totals."""
        page = self.client.get(self.url, {"tab": "volumes"})
        self.assertTemplateUsed(page, "host/partials/tab_volumes.html")
        self.assertContains(
            page, 'Volumes <span class="cnt" id="host-volume-count">2</span>', html=False
        )
        self.assertContains(page, self.volume.docker_name)
        self.assertContains(page, "evpn-fabric")
        self.assertContains(page, "/var/lib/collector")
        self.assertContains(page, "1.4\xa0GB")
        self.assertContains(page, "Orphan")
        self.assertContains(page, self.remove_url)
        self.assertContains(page, "1.7\xa0GB")
        fragment = self.client.get(self.url, {"tab": "volumes"}, **TAB)
        self.assertTemplateNotUsed(fragment, "base.html")

    def test_empty(self) -> None:
        """No volume: the empty state."""
        NodeVolume.objects.all().delete()
        OrphanVolume.objects.all().delete()
        page = self.client.get(self.url, {"tab": "volumes"}, **TAB)
        self.assertContains(page, "No volume on this host")

    def test_remove_orphan(self) -> None:
        """The modal confirms; the POST queues one job and the tab says it is queued."""
        modal = self.client.get(self.remove_url, **HTMX)
        self.assertContains(modal, 'id="m-volume-remove"')
        self.assertContains(modal, "310.0\xa0MB")
        self.assertRedirects(self.client.get(self.remove_url), self.url + "?tab=volumes")
        response = self.client.post(self.remove_url, **HTMX)
        self.assertNotIn("HX-Redirect", response)
        self.assertContains(response, 'id="host-volumes" hx-swap-oob="true"')
        self.assertContains(response, "Removal queued")
        notify = json.loads(response["HX-Trigger"])["notify"]
        self.assertEqual(notify["message"], "Removal queued for netstudio-9-17")
        job = Job.objects.get(operation__kind=Operation.Kind.VOLUME_REMOVE)
        self.assertEqual(job.payload, {"volumes": [{"docker_name": "netstudio-9-17"}]})
        page = self.client.get(self.url, {"tab": "volumes"}, **TAB)
        self.assertContains(page, "Removal queued")
        self.assertNotContains(page, self.remove_url)

    def test_refused_and_unknown(self) -> None:
        """A second removal comes back in the modal (422); an unknown name is a 404."""
        self.client.post(self.remove_url)
        response = self.client.post(self.remove_url, **HTMX)
        self.assertContains(response, "already queued", status_code=422)
        response = self.client.post(self.remove_url)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn("The removal of netstudio-9-17 is already queued.", messages)
        unknown = f"/hosts/{self.host.pk}/volumes/{self.volume.docker_name}/remove"
        self.assertEqual(self.client.post(unknown).status_code, 404)

    def test_administrators_only(self) -> None:
        """A lab user gets a 403."""
        self.client.force_login(make_user("alice", "lab_user"))
        self.assertEqual(self.client.post(self.remove_url).status_code, 403)
