"""``LabCrud``, the one place the UI, the REST API and the MCP tools go through."""

from django.test import TestCase

from apps.accounts.roles import Role
from apps.core.errors import BadRequest, Conflict, Forbidden, Invalid, NotFound
from apps.hosts.models import Host
from apps.labs.models import Lab, LabShare
from apps.labs.services.crud import LabCrud
from apps.labs.tests.helpers import make_host, make_lab, make_user


class LabCrudTests(TestCase):
    """The rules of access and the refusals, without a request."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An owner, a lab user with a read share, a viewer, a stranger and a lab."""
        cls.host = make_host(status=Host.Status.ONLINE)
        cls.owner = make_user("owner")
        cls.reader = make_user("reader")
        cls.viewer = make_user("viewer", Role.VIEWER)
        cls.stranger = make_user("stranger")
        cls.lab = make_lab(cls.owner, cls.host)
        LabShare.objects.create(lab=cls.lab, user=cls.reader, access=LabShare.Access.READ)
        LabShare.objects.create(lab=cls.lab, user=cls.viewer, access=LabShare.Access.WRITE)

    def test_get_access_levels(self) -> None:
        """No access is a 404 (also for an unknown id), too low an access a 403 with its cause."""
        self.assertEqual(LabCrud(self.owner).get(self.lab.pk).pk, self.lab.pk)
        with self.assertRaises(NotFound):
            LabCrud(self.stranger).get(self.lab.pk)
        with self.assertRaises(NotFound):
            LabCrud(self.owner).get("nope")
        with self.assertRaises(Forbidden) as read_only:
            LabCrud(self.reader).get(self.lab.pk, "write")
        self.assertEqual(read_only.exception.code, "lab_read_only")
        with self.assertRaises(Forbidden) as viewer:
            LabCrud(self.viewer).get(self.lab.pk, "write")
        self.assertEqual(viewer.exception.code, "viewer_read_only")

    def test_create_needs_a_creator_role(self) -> None:
        """A viewer cannot create; a lab user creates a draft lab they own."""
        data = {"name": "new-lab", "host": self.host.pk}
        with self.assertRaises(Forbidden) as refused:
            LabCrud(self.viewer).create(data)
        self.assertEqual(refused.exception.code, "role_not_allowed")
        lab = LabCrud(self.reader).create(data)
        self.assertEqual((lab.owner, lab.state), (self.reader, Lab.State.DRAFT))

    def test_create_invalid_carries_the_form(self) -> None:
        """A name already used on the host is a 422 with the bound form, for the UI."""
        with self.assertRaises(Invalid) as refused:
            LabCrud(self.owner).create({"name": self.lab.name, "host": self.host.pk})
        self.assertIn("name", refused.exception.form.errors)
        self.assertIn("name", refused.exception.details["fields"])

    def test_update_keeps_missing_keys(self) -> None:
        """Only the keys sent change; none at all is a 400."""
        lab = LabCrud(self.owner).update(self.lab.pk, {"description": "Core"})
        self.assertEqual((lab.name, lab.description), ("dc-fabric", "Core"))
        with self.assertRaises(BadRequest):
            LabCrud(self.owner).update(self.lab.pk, {})

    def test_update_needs_write_access(self) -> None:
        """A read share cannot change the settings."""
        with self.assertRaises(Forbidden):
            LabCrud(self.reader).update(self.lab.pk, {"description": "x"})

    def test_network_refused_when_deployed(self) -> None:
        """A deployed lab keeps its management network: a 409 on the network form."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        with self.assertRaises(Conflict) as refused:
            LabCrud(self.owner).update(self.lab.pk, {"mgmt_outbound": True})
        self.assertEqual(refused.exception.code, "lab_deployed")
        self.assertTrue(refused.exception.form.non_field_errors())

    def test_delete_needs_admin_access(self) -> None:
        """Write access is not enough to delete; the owner deletes a draft lab."""
        LabShare.objects.filter(user=self.reader).update(access=LabShare.Access.WRITE)
        with self.assertRaises(Forbidden) as refused:
            LabCrud(self.reader).delete(self.lab.pk)
        self.assertEqual(refused.exception.code, "lab_admin_only")
        LabCrud(self.owner).delete(self.lab.pk)
        self.assertFalse(Lab.objects.filter(pk=self.lab.pk).exists())
