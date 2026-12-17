"""Tests of the template form and its rows (errors shown on the field they concern)."""

from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import QueryDict
from django.test import TestCase

from apps.catalog.forms import TemplateEditor
from apps.catalog.forms.rows import EnvRows, PortForwardRows, ServiceRows, VolumeRows
from apps.catalog.models import Image
from apps.catalog.tests.helpers import EmptyCatalogTestCase, form_data, make_template
from apps.catalog.tests.images.factories import make_image


def post(data: dict) -> QueryDict:
    """Return ``data`` as a POST ``QueryDict`` (lists become repeated keys)."""
    query = QueryDict(mutable=True)
    for key, value in data.items():
        if isinstance(value, list):
            query.setlist(key, value)
        else:
            query[key] = value
    return query


class RowsTests(TestCase):
    """Repeated rows: parsing, empty rows, errors, duplicates."""

    def test_env(self) -> None:
        """Empty rows are ignored; a bad key and a duplicate are flagged on ``key``."""
        rows = EnvRows(post({"env_key": ["A", "", "1X", "A"], "env_value": ["1", "", "2", "3"]}))
        self.assertFalse(rows.is_valid())
        self.assertEqual(len(rows.rows), 3)
        self.assertIn("key", rows.rows[1].errors)
        self.assertIn("already set", rows.rows[2].errors["key"])
        self.assertEqual(rows.cleaned[0], {"key": "A", "value": "1"})

    def test_services(self) -> None:
        """Known service, port, tcp/udp, yes/no; a row with only its selects is empty; a
        service or a port given twice is flagged."""
        rows = ServiceRows(
            post(
                {
                    "svc_service": ["ssh", "", "gnmi", "ssh", "bogus"],
                    "svc_port": ["22", "", "22", "2222", "70000"],
                    "svc_protocol": ["tcp", "tcp", "tcp", "tcp", "sctp"],
                    "svc_default_on": ["yes", "yes", "no", "yes", "maybe"],
                    "svc_enable": ["", "", "gnmi on\r\nsave", "", ""],
                }
            )
        )
        self.assertFalse(rows.is_valid())
        self.assertEqual(len(rows.rows), 4)
        self.assertEqual(
            rows.cleaned[0],
            {"service": "ssh", "port": 22, "protocol": "tcp", "default_on": True, "enable": ""},
        )
        self.assertIn("port", rows.rows[1].errors)
        self.assertIn("service", rows.rows[2].errors)
        self.assertEqual(set(rows.rows[3].errors), {"service", "port", "protocol", "default_on"})
        good = ServiceRows(
            post(
                {
                    "svc_service": ["gnmi"],
                    "svc_port": ["6030"],
                    "svc_protocol": ["tcp"],
                    "svc_default_on": ["no"],
                    "svc_enable": ["gnmi on\r\nsave"],
                }
            )
        )
        self.assertTrue(good.is_valid())
        self.assertEqual(good.cleaned[0]["enable"], "gnmi on\nsave")
        self.assertFalse(good.cleaned[0]["default_on"])

    def test_service_port_and_enable_edges(self) -> None:
        """A non ASCII digit is a bad port, not a crash; CRLF counts once in the length."""
        lines = "x\r\n" * 2000
        rows = ServiceRows(
            post(
                {
                    "svc_service": ["ssh", "gnmi"],
                    "svc_port": ["²", "57400"],
                    "svc_protocol": ["tcp", "tcp"],
                    "svc_default_on": ["yes", "yes"],
                    "svc_enable": ["", lines],
                }
            )
        )
        self.assertFalse(rows.is_valid())
        self.assertIn("port", rows.rows[0].errors)
        self.assertNotIn("enable", rows.rows[1].errors)
        # The row value is stripped: the last line break goes.
        self.assertEqual(rows.cleaned[0]["enable"], ("x\n" * 2000).strip())
        braces = ServiceRows(
            post(
                {
                    "svc_service": ["snmp"],
                    "svc_port": ["161"],
                    "svc_protocol": ["udp"],
                    "svc_default_on": ["yes"],
                    "svc_enable": ["echo ${HOME}"],
                }
            )
        )
        self.assertFalse(braces.is_valid())
        self.assertIn("${VAR}", braces.rows[0].errors["enable"])
        forwards = PortForwardRows(post({"fwd_port": ["²"], "fwd_protocol": ["tcp"]}))
        self.assertFalse(forwards.is_valid())

    def test_port_forwards(self) -> None:
        """Ports 1-65535, tcp or udp; a row with only its default protocol is empty."""
        rows = PortForwardRows(
            post(
                {
                    "fwd_port": ["22", "", "70000", "022", "53"],
                    "fwd_protocol": ["tcp", "tcp", "tcp", "tcp", "sctp"],
                    "fwd_description": ["SSH", "", "", "", ""],
                }
            )
        )
        self.assertFalse(rows.is_valid())
        self.assertEqual(len(rows.rows), 4)
        self.assertIn("port", rows.rows[1].errors)
        self.assertIn("already", rows.rows[2].errors["port"])
        self.assertIn("protocol", rows.rows[3].errors)
        self.assertEqual(rows.cleaned[0], {"port": 22, "protocol": "tcp", "description": "SSH"})

    def test_volumes(self) -> None:
        """Slug names, absolute paths, both unique; refused outside apps."""
        rows = VolumeRows(
            post({"vol_name": ["data", "Data", "data", "x"], "vol_path": ["/d", "/e", "/f", "/"]})
        )
        self.assertFalse(rows.is_valid())
        self.assertEqual([sorted(r.errors) for r in rows.rows], [[], ["name"], ["name"], ["path"]])
        rows = VolumeRows(post({"vol_name": ["data"], "vol_path": ["/data"]}))
        self.assertTrue(rows.is_valid())
        rows.refuse_for("Router")
        self.assertTrue(rows.has_errors)

    def test_initial(self) -> None:
        """Unbound rows show the saved values."""
        rows = PortForwardRows(initial=[{"port": 22, "protocol": "tcp", "description": "SSH"}])
        self.assertEqual(
            rows.rows[0].values,
            {"port": "22", "protocol": "tcp", "description": "SSH", "web": ""},
        )


class EditorTests(EmptyCatalogTestCase):
    """The whole form: images, memory, files, license, category rules."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Two SR Linux versions and nginx in the library, plus a failed pull."""
        super().setUpTestData()
        make_image("ghcr.io/nokia/srlinux", "25.7.1")
        make_image("ghcr.io/nokia/srlinux", "24.10.1")
        make_image("nginx", "1.29-alpine")
        make_image("broken", "1", status=Image.Status.FAILED)

    def editor(self, files=None, instance=None, **overrides) -> TemplateEditor:
        """Return a bound editor with the valid data and ``overrides``."""
        return TemplateEditor(post(form_data(**overrides)), files or {}, instance=instance)

    def test_valid_create(self) -> None:
        """Memory in GB is stored in MB; allowed images include the default one."""
        editor = self.editor(memory_gb="0.25", allowed_images=["ghcr.io/nokia/srlinux:24.10.1"])
        self.assertTrue(editor.is_valid(), editor.form.errors)
        template = editor.save()
        self.assertEqual(template.memory_mb, 256)
        self.assertEqual(
            sorted(template.images.values_list("reference", flat=True)),
            ["ghcr.io/nokia/srlinux:24.10.1", "ghcr.io/nokia/srlinux:25.7.1"],
        )
        self.assertEqual([str(f) for f in template.port_forwards.all()], ["22/tcp"])

    def test_console_command(self) -> None:
        """The console command is kept as typed; open quotes and too many words are refused."""
        editor = self.editor(console_command="  Cli -p 15 ")
        self.assertTrue(editor.is_valid(), editor.form.errors)
        self.assertEqual(editor.save().console_command, "Cli -p 15")
        for bad in ('Cli "-p', " ".join(["w"] * 17)):
            editor = self.editor(name="Other", console_command=bad)
            self.assertFalse(editor.is_valid())
            self.assertIn("console_command", editor.form.errors)

    def test_image_choices(self) -> None:
        """Only ready live images are offered; an unknown one is refused."""
        editor = self.editor(default_image="broken:1")
        self.assertFalse(editor.is_valid())
        self.assertIn("default_image", editor.form.errors)
        choices = [value for value, _ in editor.form.fields["default_image"].choices]
        self.assertNotIn("broken:1", choices)

    def test_searchable_image_selects(self) -> None:
        """Both image selects are advanced selects, options carry vendor and OS."""
        form = TemplateEditor().form
        default = str(form["default_image"])
        self.assertIn("data-as", default)
        self.assertIn(
            '<option value="ghcr.io/nokia/srlinux:25.7.1" data-meta="Nokia · SR Linux">', default
        )
        self.assertIn('<small class="as-meta">Nokia · SR Linux</small>', default)
        allowed = str(form["allowed_images"])
        self.assertIn("as-multiple", allowed)
        self.assertIn("multiple", allowed)
        self.assertIn('data-meta="Linux · nginx"', allowed)

    def test_image_gone_from_library(self) -> None:
        """An image the template names stays selectable after leaving the library."""
        template = make_template(default_image="old/image:1")
        editor = TemplateEditor(instance=template)
        labels = dict(editor.form.fields["default_image"].choices)
        self.assertEqual(labels["old/image:1"], "old/image:1 (not in the library)")
        self.assertTrue(self.editor(instance=template, default_image="old/image:1").is_valid())

    def test_errors_on_fields(self) -> None:
        """A bad pattern, CPU and a duplicate name are reported on their field."""
        make_template()
        editor = self.editor(if_pattern="port", cpu="0", if_max="0")
        self.assertFalse(editor.is_valid())
        self.assertEqual(set(editor.form.errors), {"name", "if_pattern", "cpu", "if_max"})
        self.assertIn("{n}", editor.form.errors["if_pattern"][0])
        self.assertIn("is-invalid", editor.form.fields["if_pattern"].widget.attrs["class"])
        self.assertEqual(editor.error_count, 4)
        self.assertEqual(editor.error_tabs, ["general", "image"])
        self.assertEqual(TemplateEditor().error_tabs, [])

    def test_volumes_need_app(self) -> None:
        """Volumes on a router are refused, on the category and the volume section."""
        editor = self.editor(vol_name=["data"], vol_path=["/data"])
        self.assertFalse(editor.is_valid())
        self.assertIn("category", editor.form.errors)
        self.assertTrue(editor.volumes.error)
        # The category on General, the volumes on Configuration: both tabs are marked.
        self.assertEqual(editor.error_tabs, ["general", "config"])
        app = self.editor(
            name="Web",
            category="app",
            kind="linux",
            default_image="nginx:1.29-alpine",
            vol_name=["html"],
            vol_path=["/usr/share/nginx/html"],
            allow_any_image="on",
        )
        self.assertTrue(app.is_valid(), app.form.errors)
        template = app.save()
        self.assertEqual([str(v) for v in template.volumes.all()], ["html:/usr/share/nginx/html"])
        self.assertFalse(template.config_extraction)
        self.assertTrue(template.allow_any_image)

    def test_startup_file_replaces_text(self) -> None:
        """An uploaded startup configuration replaces the typed one."""
        upload = SimpleUploadedFile("srl.cfg", b"set / system name host-name {{ node_name }}")
        editor = self.editor(files={"startup_file": upload}, startup_config="typed")
        self.assertTrue(editor.is_valid(), editor.form.errors)
        self.assertIn("{{ node_name }}", editor.save().startup_config)

    def test_license(self) -> None:
        """Uploaded encrypted, kept when nothing is sent, removed on request."""
        upload = SimpleUploadedFile("fgt.lic", b"-----BEGIN FGT VM LICENSE-----\nABC\n")
        editor = self.editor(files={"license_file": upload})
        self.assertTrue(editor.is_valid(), editor.form.errors)
        template = editor.save()
        self.assertIn("ABC", template.get_license())
        self.assertEqual(template.license_filename, "fgt.lic")
        kept = self.editor(instance=template)
        self.assertTrue(kept.is_valid())
        self.assertTrue(kept.save().has_license)
        removed = self.editor(instance=template, license_remove="on")
        self.assertTrue(removed.is_valid())
        self.assertFalse(removed.save().has_license)

    def test_type_and_credentials(self) -> None:
        """Type and default login: password encrypted, shown as the login."""
        editor = self.editor(
            clab_type="ixr-d2l", credentials_username="admin", credentials_password="NokiaSrl1!"
        )
        self.assertTrue(editor.is_valid(), editor.form.errors)
        template = editor.save()
        self.assertEqual(template.clab_type, "ixr-d2l")
        self.assertNotIn("NokiaSrl1", template.credentials_password_encrypted)
        self.assertEqual(template.login_hint, "admin / NokiaSrl1!")
        shown = TemplateEditor(instance=template).form["credentials_password"]
        self.assertIn("NokiaSrl1!", str(shown))
        orphan = self.editor(instance=template, credentials_username="", credentials_password="x")
        self.assertFalse(orphan.is_valid())
        self.assertIn("credentials_username", orphan.form.errors)
        hint = self.editor(instance=template, credentials_username="", credentials_hint="a / b")
        self.assertTrue(hint.is_valid(), hint.form.errors)
        self.assertEqual(hint.save().login_hint, "a / b")

    def test_binary_license_refused(self) -> None:
        """A license must be a UTF-8 text file."""
        upload = SimpleUploadedFile("fgt.lic", b"\xff\xfe\x00")
        editor = self.editor(files={"license_file": upload})
        self.assertFalse(editor.is_valid())
        self.assertIn("license_file", editor.form.errors)

    def test_app_shows_extraction_off_and_disabled(self) -> None:
        """An app template shows extraction off and disabled, never on (apps have no extraction)."""
        app = make_template(
            "Grafana", category="app", kind="linux", default_image="nginx:1.29-alpine"
        )
        widget = TemplateEditor(instance=app).form["config_extraction"]
        self.assertIn("disabled", str(widget))
        self.assertNotIn("checked", str(widget))
        bound = self.editor(category="app", netmap_type="server").form["config_extraction"]
        self.assertIn("disabled", str(bound))
        self.assertNotIn("checked", str(bound))

    def test_kind_without_extraction_off_and_disabled(self) -> None:
        """A kind without extraction (linux, generic_vm) shows the switch off and disabled;
        saving keeps it off. XRd extracts since 2026-11-06 (xrcmd)."""
        editor = self.editor(name="Box", kind="linux", config_extraction="on")
        self.assertIn("disabled", str(editor.form["config_extraction"]))
        self.assertTrue(editor.is_valid(), editor.form.errors)
        self.assertFalse(editor.save().config_extraction)
        generic_vm = self.editor(name="Our VM", kind="generic_vm", config_extraction="on")
        self.assertIn("disabled", str(generic_vm.form["config_extraction"]))
        self.assertTrue(generic_vm.is_valid(), generic_vm.form.errors)
        self.assertFalse(generic_vm.save().config_extraction)
        xrd = self.editor(name="Cisco XRd", kind="cisco_xrd", config_extraction="on")
        self.assertNotIn("disabled", str(xrd.form["config_extraction"]))

    def test_router_extraction_enabled(self) -> None:
        """A router keeps the switch enabled, and its submitted value counts."""
        editor = self.editor()
        self.assertNotIn("disabled", str(editor.form["config_extraction"]))
        self.assertTrue(editor.is_valid(), editor.form.errors)
        self.assertTrue(editor.save().config_extraction)

    def test_if_start(self) -> None:
        """Interfaces numbered from 0 when the form says so, from 1 when it says nothing."""
        editor = self.editor(name="Cisco XRd", if_pattern="Gi0-0-0-{n}", if_start="0")
        self.assertTrue(editor.is_valid(), editor.form.errors)
        self.assertEqual(editor.save().interface_name(1), "Gi0-0-0-0")
        data = form_data()
        data.pop("if_start", None)
        editor = TemplateEditor(post(data), {})
        self.assertTrue(editor.is_valid(), editor.form.errors)
        self.assertEqual(editor.save().if_start, 1)

    def test_new_template_proposes_ssh(self) -> None:
        """An empty form proposes the SSH service on 22/tcp, ticked on new nodes."""
        editor = TemplateEditor()
        self.assertEqual(
            editor.services.rows[0].values,
            {"service": "ssh", "port": "22", "protocol": "tcp", "default_on": "yes", "enable": ""},
        )
        self.assertEqual(editor.port_forwards.rows, [])
