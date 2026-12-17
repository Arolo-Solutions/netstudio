"""Import into an existing lab from its own menu: what changes, when a stop
is needed, and what an Export brought back keeps (volumes, labels, rule names, addresses)."""

import io
import zipfile

from django.test import TestCase

from apps.catalog.models import TemplateService
from apps.hosts.models import Host
from apps.labs.models import Lab, NodeVolume, PortForward
from apps.labs.services.clab_files import read_clab_zip
from apps.labs.services.configs import add_version, export_zip
from apps.labs.services.importing import import_topology, preview_import
from apps.labs.tests.helpers import make_host, make_lab, make_node, make_user
from apps.labs.tests.topology_data import make_templates


class LabFixture(TestCase):
    """A stopped lab: r1 (automatic address, a label, a named SSH rule, a saved version), an
    app with a volume, a link; the template of r1 forwards gNMI on new nodes."""

    def setUp(self) -> None:
        templates = make_templates()
        self.owner = make_user("ana")
        host = make_host()
        Host.objects.filter(pk=host.pk).update(port_range_start=20000, port_range_end=20999)
        host.refresh_from_db()
        self.lab = make_lab(
            self.owner, host, name="dc", state=Lab.State.STOPPED, mgmt_subnet="172.20.5.0/24"
        )
        srl = templates["srl"]
        TemplateService.objects.create(template=srl, service="gnmi", port=57400, default_on=True)
        self.r1 = make_node(
            self.lab, srl, "r1", label="core", mgmt_ipv4="172.20.5.11", mgmt_mode="auto"
        )
        self.r2 = make_node(self.lab, srl, "r2")
        self.app = make_node(self.lab, templates["linux"], "app1")
        self.volume = NodeVolume.objects.create(
            node=self.app, lab=self.lab, name="data", path="/data", docker_name="netstudio-9-1"
        )
        PortForward.objects.create(
            lab=self.lab, node=self.r1, node_port=22, host_port=20010, description="SSH"
        )
        self.lab.links.create(
            a_node=self.r1, a_interface="e1-1", b_node=self.r2, b_interface="e1-1"
        )
        add_version(self.r1, b"set / system name host-name r1\n", "manual", self.owner)

    def export(self, topology=None, configs=None):
        """The Export of the lab, read as an import zip; ``topology(text)`` edits the YAML,
        ``configs`` replaces the ``configs/<node>.cfg`` files."""
        source = zipfile.ZipFile(io.BytesIO(export_zip(Lab.objects.get(pk=self.lab.pk))))
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as target:
            for info in source.infolist():
                data = source.read(info)
                if info.filename.endswith(".clab.yml") and topology:
                    data = topology(data.decode()).encode()
                for node, text in (configs or {}).items():
                    if info.filename.endswith(f"configs/{node}.cfg"):
                        data = text.encode()
                target.writestr(info, data)
        return read_clab_zip(out.getvalue())


class ImportIntoTests(LabFixture):
    """What the file changes, and the import itself."""

    def test_own_export_changes_nothing(self) -> None:
        """The Export of the lab brought back: no change, no new version, no stop."""
        files = self.export()
        preview = preview_import(files.text, files, self.lab)
        self.assertEqual(preview.errors, [])
        self.assertTrue(preview.empty, (preview.changes, preview.configs))
        self.assertFalse(preview.needs_stop)

    def test_replace_by_own_export_keeps_everything(self) -> None:
        """Volume row and data, label, rule name, automatic address, link row, no gNMI rule
        added from the template defaults."""
        link = self.lab.links.get()
        files = self.export()
        outcome = import_topology(
            files.text, files, name="", host=None, owner=self.owner, replace=self.lab
        )
        self.assertEqual(outcome.errors, [])
        r1 = self.lab.nodes.get(name="r1")
        self.assertEqual((r1.label, r1.mgmt_mode), ("core", "auto"))
        self.assertEqual(
            list(r1.port_forwards.values_list("node_port", "description")), [(22, "SSH")]
        )
        self.assertEqual(
            list(NodeVolume.objects.filter(node__name="app1").values_list("pk", flat=True)),
            [self.volume.pk],
        )
        self.assertEqual(list(self.lab.links.values_list("pk", flat=True)), [link.pk])
        self.assertEqual(r1.configs.count(), 1)

    def test_running_lab_forwards_and_configs_only(self) -> None:
        """A running lab: a new rule and a new configuration need no stop; the rule is
        pending, the configuration the next version."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        self.lab.refresh_from_db()
        files = self.export(
            topology=lambda text: text.replace(
                "- 20010:22/tcp", "- 20010:22/tcp\n        - 830/tcp"
            ),
            configs={"r1": "set / system name host-name r1-new\n"},
        )
        text = files.text
        preview = preview_import(text, files, self.lab)
        self.assertEqual(preview.changes, ["Port forward added: r1:830/tcp (pending)"])
        self.assertEqual(preview.configs, ["r1"])
        self.assertFalse(preview.needs_stop)
        outcome = import_topology(
            text, files, name="", host=None, owner=self.owner, replace=self.lab
        )
        self.assertEqual(outcome.errors, [])
        rule = PortForward.objects.get(node__name="r1", node_port=830)
        self.assertEqual(rule.status, PortForward.Status.PENDING_ADD)
        self.assertEqual(self.r1.configs.count(), 2)

    def test_running_lab_node_change_needs_a_stop(self) -> None:
        """A node added (or removed) on a running lab: the preview says to stop it."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        self.lab.refresh_from_db()
        files = self.export(
            topology=lambda text: text.replace(
                "  links:", "    r3:\n      kind: nokia_srlinux\n  links:"
            )
        )
        preview = preview_import(files.text, files, self.lab)
        self.assertIn("Node added: r3", preview.changes)
        self.assertTrue(preview.needs_stop)


class ImportIntoViewTests(LabFixture):
    """The dialog of the menu of the lab: pick, see the changes, import."""

    def url(self) -> str:
        from django.urls import reverse

        return reverse("labs:import-into", args=[self.lab.pk])

    def upload(self, files_text: str, name: str = "dc.clab.yml"):
        from django.core.files.uploadedfile import SimpleUploadedFile

        return SimpleUploadedFile(name, files_text.encode(), "application/x-yaml")

    def zip_upload(self, **edits):
        from django.core.files.uploadedfile import SimpleUploadedFile

        files = self.export(**edits)
        return SimpleUploadedFile("dc.zip", self._zip_bytes(files), "application/zip")

    @staticmethod
    def _zip_bytes(files) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as target:
            for info in files.archive.infolist():
                target.writestr(info, files.archive.read(info))
        return out.getvalue()

    def test_menu_and_dialog(self) -> None:
        from django.urls import reverse

        from apps.labs.tests.helpers import HTMX

        self.client.force_login(self.owner)
        page = self.client.get(reverse("labs:detail", args=[self.lab.pk]))
        self.assertContains(page, 'data-action="import-into"')
        dialog = self.client.get(self.url(), **HTMX)
        self.assertContains(dialog, "Import into dc")
        self.assertContains(dialog, 'data-action="import-into-preview"')

    def test_preview_then_import(self) -> None:
        """A rule added: the dialog lists it, keeps the file under a token, imports on
        confirmation."""
        from apps.labs.tests.helpers import HTMX

        self.client.force_login(self.owner)
        upload = self.zip_upload(
            topology=lambda text: text.replace(
                "- 20010:22/tcp", "- 20010:22/tcp\n        - 830/tcp"
            )
        )
        response = self.client.post(self.url(), {"file": upload}, **HTMX)
        self.assertContains(response, "Port forward added: r1:830/tcp")
        self.assertContains(response, 'data-action="import-into-confirm"')
        self.assertFalse(PortForward.objects.filter(node__name="r1", node_port=830).exists())
        token = response.context["token"]
        response = self.client.post(self.url(), {"token": token}, **HTMX)
        self.assertEqual(response.status_code, 204, response.content[:300])
        self.assertTrue(PortForward.objects.filter(node__name="r1", node_port=830).exists())
        # The token is used once.
        again = self.client.post(self.url(), {"token": token}, **HTMX)
        self.assertEqual(again.status_code, 422)
        self.assertContains(again, "The file is no longer kept", status_code=422)

    def test_running_lab_node_added_asks_to_stop(self) -> None:
        from apps.labs.tests.helpers import HTMX

        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        self.client.force_login(self.owner)
        upload = self.zip_upload(
            topology=lambda text: text.replace(
                "  links:", "    r3:\n      kind: nokia_srlinux\n  links:"
            )
        )
        response = self.client.post(self.url(), {"file": upload}, **HTMX)
        self.assertContains(response, "Stop the lab first")
        self.assertContains(response, 'data-action="import-into-stop"')
        self.assertNotContains(response, 'data-action="import-into-confirm"')

    def test_lab_in_an_operation_is_a_form_error(self) -> None:
        """A lab that is deploying answers the dialog with 422 and the reason, not 409 (which
        the page does not swap)."""
        from apps.labs.tests.helpers import HTMX

        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.DEPLOYING)
        self.client.force_login(self.owner)
        response = self.client.post(self.url(), {"file": self.zip_upload()}, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "import once the operation in progress ends", status_code=422)

    def test_same_file_changes_nothing(self) -> None:
        from apps.labs.tests.helpers import HTMX

        self.client.force_login(self.owner)
        response = self.client.post(self.url(), {"file": self.zip_upload()}, **HTMX)
        self.assertContains(response, "Nothing changes")

    def test_reader_refused(self) -> None:
        from apps.labs.models import LabShare
        from apps.labs.tests.helpers import HTMX

        reader = make_user("bob")
        LabShare.objects.create(lab=self.lab, user=reader, access=LabShare.Access.READ)
        self.client.force_login(reader)
        self.assertEqual(self.client.get(self.url(), **HTMX).status_code, 403)
        from django.urls import reverse

        page = self.client.get(reverse("labs:detail", args=[self.lab.pk]))
        self.assertNotContains(page, 'data-action="import-into"')
