"""Tests of the reference data a new database ships with (data migration catalog.0004)."""

import json
from importlib import import_module

from django.apps import apps as django_apps
from django.contrib.staticfiles import finders
from django.test import TestCase

from apps.accounts.roles import Role
from apps.catalog.models import Pack, PackSource, Registry, Stack, Template
from apps.catalog.services.crud import StackCrud
from apps.catalog.services.icons import builtin_icons
from apps.catalog.services.kind_defaults import KIND_DEFAULTS
from apps.catalog.services.stacks import check_definition
from apps.catalog.tests.helpers import make_template
from apps.core import crypto
from apps.labs.tests.helpers import make_host, make_lab, make_node, make_user

shipped = import_module("apps.catalog.migrations.0004_reference_data")


class ShippedTemplatesTests(TestCase):
    """The rows the migration leaves in every new database."""

    def test_one_per_kind(self) -> None:
        """Every kind of the form has its template, every one enabled."""
        templates = {t.kind: t for t in Template.objects.all()}
        self.assertEqual(set(templates), set(Template.Kind.values))
        self.assertFalse(Template.objects.filter(enabled=False).exists())

    def test_defaults(self) -> None:
        """Values of the shipped templates: image, interfaces, resources, SSH, extraction."""
        xrd = Template.objects.get(slug="xrd")
        self.assertEqual(xrd.default_image, "")
        self.assertEqual((xrd.if_pattern, xrd.if_start, xrd.if_max), ("Gi0-0-0-{n}", 0, 16))
        self.assertTrue(xrd.config_extraction)
        self.assertEqual(xrd.allowed_references(), [])
        self.assertEqual(
            [(str(f), f.default_on, bool(f.enable)) for f in xrd.services.all()],
            [("SSH 22/tcp", True, False), ("NETCONF 830/tcp", True, False),
             ("gNMI 57400/tcp", True, True)],
        )  # fmt: skip
        self.assertFalse(xrd.port_forwards.exists())
        n9kv = Template.objects.get(slug="n9kv")
        self.assertEqual((n9kv.netmap_type, n9kv.memory_mb, n9kv.if_max), ("switch", 12288, 64))
        self.assertTrue(n9kv.config_extraction)
        fortigate = Template.objects.get(slug="fortigate")
        self.assertEqual(fortigate.if_pattern, "eth{n}")
        self.assertEqual((fortigate.cpu, fortigate.memory_mb), (1, 2048))
        self.assertEqual(fortigate.login_hint, "admin / NetStudio#2026")
        linux = Template.objects.get(slug="linux")
        self.assertEqual((linux.category, linux.netmap_type), ("app", "server"))
        self.assertFalse(linux.port_forwards.exists())
        self.assertFalse(linux.services.exists())
        routeros = Template.objects.get(slug="routeros")
        self.assertEqual(
            (routeros.name, routeros.vendor, routeros.kind),
            ("MikroTik RouterOS", "MikroTik", "mikrotik_ros"),
        )
        self.assertEqual(
            (routeros.if_pattern, routeros.if_start, routeros.if_max), ("eth{n}", 1, 31)
        )
        self.assertEqual((routeros.cpu, routeros.memory_mb), (1, 512))
        self.assertEqual(routeros.login_hint, "admin / admin")
        self.assertTrue(routeros.config_extraction)
        self.assertEqual(routeros.default_image, "")
        self.assertFalse(routeros.images.exists())
        self.assertEqual([str(service) for service in routeros.services.all()], ["SSH 22/tcp"])
        self.assertFalse(routeros.port_forwards.exists())
        ubuntu = Template.objects.get(slug="ubuntu-vm")
        self.assertEqual(
            (ubuntu.name, ubuntu.vendor, ubuntu.kind, ubuntu.category, ubuntu.netmap_type),
            ("Ubuntu VM", "Canonical", "generic_vm", "router", "server"),
        )
        self.assertEqual((ubuntu.if_pattern, ubuntu.if_start, ubuntu.if_max), ("eth{n}", 1, 16))
        # The form fills the same for a template made by hand with the kind.
        generic_vm = KIND_DEFAULTS["generic_vm"]
        self.assertEqual(
            (ubuntu.if_max, ubuntu.netmap_type), (generic_vm["if_max"], generic_vm["netmap_type"])
        )
        self.assertEqual((ubuntu.cpu, ubuntu.memory_mb), (2, 4096))
        self.assertEqual(ubuntu.login_hint, "clab / clab@123")
        self.assertFalse(ubuntu.config_extraction)
        self.assertFalse(ubuntu.supports_extraction)
        self.assertEqual(ubuntu.default_image, "")
        self.assertFalse(ubuntu.images.exists())
        self.assertEqual([str(service) for service in ubuntu.services.all()], ["SSH 22/tcp"])
        self.assertFalse(ubuntu.port_forwards.exists())
        for template in Template.objects.all():
            template.full_clean()

    def test_fortigate_login(self) -> None:
        """FortiGate ships with 1 vCPU, 2048 MB and the login admin / NetStudio#2026, encrypted."""
        fortigate = Template.objects.get(kind="fortinet_fortigate")
        self.assertEqual((fortigate.cpu, fortigate.memory_mb), (1, 2048))
        self.assertEqual(fortigate.credentials_username, "admin")
        self.assertEqual(crypto.decrypt(fortigate.credentials_password_encrypted), "NetStudio#2026")
        self.assertEqual(fortigate.credentials_hint, "admin / NetStudio#2026")

    def test_licensed_templates_ship_without_image(self) -> None:
        """A new install cannot pull the licensed images: those templates name none, and no
        template points at a private registry. SR Linux and Linux keep their public image."""
        for slug in ("ceos", "xrd", "crpd", "n9kv", "c8000v", "fortigate", "panos"):
            with self.subTest(slug=slug):
                template = Template.objects.get(slug=slug)
                self.assertEqual(template.default_image, "")
                self.assertFalse(template.images.exists())
                self.assertTrue(template.enabled)
        srl = Template.objects.get(slug="srlinux")
        self.assertEqual(srl.allowed_references(), ["ghcr.io/nokia/srlinux:25.7.1"])
        linux = Template.objects.get(slug="linux")
        self.assertEqual(linux.default_image, "ghcr.io/srl-labs/network-multitool:latest")
        for template in Template.objects.all():
            for reference in template.allowed_references():
                self.assertNotIn("arolo-solutions.com", reference)

    def test_existing_kind_is_kept(self) -> None:
        """A kind that has a template already is skipped, never overwritten."""
        Template.objects.all().delete()
        mine = make_template("My SR Linux", cpu="1")
        shipped.create_reference_data(django_apps, None)
        self.assertEqual(Template.objects.filter(kind="nokia_srlinux").get(), mine)
        self.assertEqual(Template.objects.count(), len(Template.Kind.values))

    def test_reverse_keeps_used_templates(self) -> None:
        """The reverse migration removes the shipped templates that no node uses."""
        srl = Template.objects.get(slug="srlinux")
        make_node(make_lab(make_user("ana"), make_host()), srl)
        shipped.delete_reference_data(django_apps, None)
        self.assertEqual(list(Template.objects.all()), [srl])


#: The shipped stacks of open source tools, by slug: their logo, their web member, their login.
OPEN_SOURCE = {
    "netbox": ("netbox", "netbox", None),
    "infrahub": ("infrahub", "server", {"username": "admin", "password": "infrahub"}),
}


def shipped_stack_rows() -> list[dict]:
    """The stack rows of ``reference_data.json``."""
    return json.loads(shipped.DATA.read_text(encoding="utf-8"))["stacks"]


class ShippedStackDefinitionsTests(TestCase):
    """Every shipped stack passes the checks of the stack page and of ``save_stack``."""

    def test_rows_match_their_definition(self) -> None:
        """The parsed fields of a row are what the check of its definition text gives."""
        for row in shipped_stack_rows():
            with self.subTest(stack=row["slug"]):
                checked = check_definition(row["definition"])
                self.assertEqual(checked.errors, [])
                for name in ("web", "login", "secrets", "members"):
                    self.assertEqual(row[name], checked.definition[name], name)

    def test_saved_again_through_save_stack(self) -> None:
        """Saved again as the MCP tool save_stack does (the form of the stack page, then
        ``stacks.save_stack``): no error, nothing changes."""
        admin = make_user("root", Role.ADMINISTRATOR)
        for row in shipped_stack_rows():
            with self.subTest(stack=row["slug"]):
                stack = Stack.objects.get(slug=row["slug"])
                saved = StackCrud(admin).save_definition(row, stack_id=stack.pk)
                for name in ("name", "logo", "vendor", "instance_name", "web", "login"):
                    self.assertEqual(getattr(saved, name), row[name], name)
                for name in ("secrets", "members", "steps", "api"):
                    self.assertEqual(getattr(saved, name), row[name], name)

    def test_logos_and_map_icons(self) -> None:
        """Each logo has its file under static/ and its NetMap icon; NetBox and Infrahub use
        their own, pinned images, and the logins of their tools."""
        icons = builtin_icons()
        for logo in Stack.Logo.values:
            with self.subTest(logo=logo):
                self.assertIsNotNone(finders.find(Stack(logo=logo).logo_static))
                self.assertTrue(icons[f"stack-{logo}"].startswith("<svg "))
                self.assertNotIn(" id=", icons[f"stack-{logo}"])
        for slug, (logo, web, login) in OPEN_SOURCE.items():
            with self.subTest(stack=slug):
                stack = Stack.objects.get(slug=slug)
                self.assertEqual((stack.logo, stack.web, stack.login), (logo, web, login))
                self.assertTrue(stack.enabled)
                for member in stack.members:
                    self.assertNotIn(":latest", member["image"])
                    self.assertNotIn("arolo-solutions.com", member["image"])
        infrahub = Stack.objects.get(slug="infrahub")
        self.assertEqual(
            infrahub.member_keys,
            ["server", "task-worker", "task-manager", "task-manager-db", "database",
             "message-queue", "cache"],
        )  # fmt: skip
        self.assertEqual(infrahub.member("server")["forwards"][0]["port"], 8000)


class ShippedRowsTests(TestCase):
    """The stacks, registries and pack source of a new database."""

    def test_stacks_name_no_customer_and_no_development_tag(self) -> None:
        """The three Prelude stacks, NetBox and Infrahub, their comments free of internal
        names."""
        self.assertEqual(
            set(Stack.objects.values_list("slug", flat=True)),
            {"prelude-collector", "prelude-maestro", "prelude-topology-engine", *OPEN_SOURCE},
        )
        old_name = "".join(("Li", "nkt"))
        for stack in Stack.objects.all():
            with self.subTest(stack=stack.slug):
                self.assertNotIn(old_name.lower(), stack.definition.lower())
                self.assertNotIn("dev-latest", stack.definition)

    def test_registries_are_anonymous_arolo_the_default(self) -> None:
        """Docker Hub, GHCR and the Arolo registry, no credential; one default."""
        registries = {r.url: r for r in Registry.objects.all()}
        self.assertEqual(
            set(registries), {"registry-1.docker.io", "ghcr.io", "registry.arolo-solutions.com"}
        )
        self.assertTrue(
            all(r.auth == "anonymous" and not r.secret_encrypted for r in registries.values())
        )
        self.assertEqual(
            list(Registry.objects.filter(is_default=True).values_list("url", flat=True)),
            ["registry.arolo-solutions.com"],
        )

    def test_pack_source_is_the_public_repository(self) -> None:
        """No credential: the repository is public."""
        source = PackSource.objects.get()
        self.assertEqual(source.url, "https://github.com/Arolo-Solutions/netstudio-packs.git")
        self.assertEqual((source.auth, source.default_ref), ("none", "main"))
        self.assertFalse(source.has_secret)

    def test_rows_already_there_are_kept(self) -> None:
        """Run again: a registry, a stack and a source that exist are not duplicated or changed."""
        PackSource.objects.update(name="Ours")
        Registry.objects.filter(url="ghcr.io").update(name="GitHub")
        shipped.create_reference_data(django_apps, None)
        self.assertEqual(list(PackSource.objects.values_list("name", flat=True)), ["Ours"])
        self.assertEqual(Registry.objects.get(url="ghcr.io").name, "GitHub")
        self.assertEqual(Registry.objects.filter(is_default=True).count(), 1)
        self.assertEqual(Stack.objects.count(), 5)

    def test_reverse_keeps_a_source_with_packs(self) -> None:
        """Undoing removes the source only while no pack was added from it."""
        source = PackSource.objects.get()
        Pack.objects.create(name="Demo", slug="demo", source=source, folder="demo")
        shipped.delete_reference_data(django_apps, None)
        self.assertTrue(PackSource.objects.filter(pk=source.pk).exists())
