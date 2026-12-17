"""Reference data: what a new database ships with, read from ``reference_data.json``.

- The node templates, one per supported kind, with their images, management services, port
  forwards, environment and volumes. The licensed router and firewall templates (cEOS, XRd, cRPD,
  Nexus 9000v, Catalyst 8000V, FortiGate, PAN-OS, OcNOS) ship with no image: their images need a
  vendor account, so an administrator uploads, pulls or builds one and chooses it in the template.
  RouterOS ships with no image either: it is built from the MikroTik CHR disk. So does the Ubuntu
  VM (kind ``generic_vm``): it is built from an Ubuntu cloud image.
- The stacks of the Prelude tools (Collector, Maestro, Topology Engine). They use the ``latest``
  tag of their image on registry.arolo-solutions.com, so a lab always starts the current product.
- The stacks of two open source sources of truth, NetBox and Infrahub, their images pinned.
- The registries, all anonymous: Docker Hub, GitHub Container Registry and the Arolo registry
  (public images of the Prelude tools), the default one.
- The pack source "NetStudio packs", the public repository
  ``https://github.com/Arolo-Solutions/netstudio-packs.git``; its packs appear after "Refresh".

The FortiGate template also gets the login ``admin / NetStudio#2026`` (FortiOS refuses a shorter
password at bootstrap); the password is stored encrypted with the key of the server, so it is not
in the JSON file.

A row is made only when none has its key yet (template kind, stack slug, registry URL, pack
source URL), so running it on a database that has them leaves that database alone.
"""

import json
from pathlib import Path

from django.db import migrations
from django.db.models import ProtectedError

from apps.core import crypto

DATA = Path(__file__).with_name("reference_data.json")

#: Logins set on a shipped template at creation, by kind: (username, password).
LOGINS = {"fortinet_fortigate": ("admin", "NetStudio#2026")}

#: The rows of a template, by related name, and their model.
CHILDREN = {
    "images": "TemplateImage",
    "services": "TemplateService",
    "port_forwards": "TemplatePortForward",
    "env": "TemplateEnv",
    "volumes": "TemplateVolume",
}


def create_reference_data(apps, schema_editor) -> None:
    """Create the templates and their rows, the stacks, the registries and the pack source."""
    Template = apps.get_model("catalog", "Template")
    Stack = apps.get_model("catalog", "Stack")
    Registry = apps.get_model("catalog", "Registry")
    PackSource = apps.get_model("catalog", "PackSource")
    data = json.loads(DATA.read_text(encoding="utf-8"))
    for row in data["templates"]:
        fields = dict(row)
        children = {name: fields.pop(name) for name in CHILDREN}
        if Template.objects.filter(kind=fields["kind"]).exists():
            continue
        if fields["kind"] in LOGINS:
            username, password = LOGINS[fields["kind"]]
            fields["credentials_username"] = username
            fields["credentials_password_encrypted"] = crypto.encrypt(password)
        template = Template.objects.create(**fields)
        for name, model in CHILDREN.items():
            Child = apps.get_model("catalog", model)
            Child.objects.bulk_create(
                [Child(template=template, **child) for child in children[name]]
            )
    for row in data["stacks"]:
        Stack.objects.get_or_create(slug=row["slug"], defaults=row)
    for row in data["registries"]:
        fields = dict(row)
        if fields["is_default"] and Registry.objects.filter(is_default=True).exists():
            fields["is_default"] = False
        Registry.objects.get_or_create(url=fields["url"], defaults=fields)
    for row in data["pack_sources"]:
        PackSource.objects.get_or_create(url=row["url"], defaults=row)


def delete_reference_data(apps, schema_editor) -> None:
    """Remove the shipped rows that nothing uses."""
    Template = apps.get_model("catalog", "Template")
    Stack = apps.get_model("catalog", "Stack")
    Registry = apps.get_model("catalog", "Registry")
    PackSource = apps.get_model("catalog", "PackSource")
    data = json.loads(DATA.read_text(encoding="utf-8"))
    PackSource.objects.filter(
        url__in=[row["url"] for row in data["pack_sources"]], packs__isnull=True
    ).delete()
    Registry.objects.filter(
        url__in=[row["url"] for row in data["registries"]], images__isnull=True
    ).delete()
    Stack.objects.filter(slug__in=[row["slug"] for row in data["stacks"]]).delete()
    for row in data["templates"]:
        template = Template.objects.filter(slug=row["slug"]).first()
        if template is not None:
            try:
                template.delete()
            except ProtectedError:
                continue


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0003_initial"),
    ]

    operations = [
        migrations.RunPython(create_reference_data, delete_reference_data),
    ]
