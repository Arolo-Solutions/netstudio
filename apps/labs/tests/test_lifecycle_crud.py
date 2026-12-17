"""``LabLifecycle``: start, stop and apply for the UI, the REST API and the MCP tools."""

from django.test import TestCase

from apps.core.errors import BadRequest, Conflict, Forbidden, NotFound
from apps.hosts.models import Host
from apps.labs.models import LabShare
from apps.labs.services.lifecycle_crud import LabLifecycle
from apps.labs.tests.helpers import make_host, make_lab, make_user


class LabLifecycleTests(TestCase):
    """Access, argument checks and the translation of a refusal."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An owner, a reader and an empty draft lab."""
        cls.owner = make_user("owner")
        cls.reader = make_user("reader")
        cls.stranger = make_user("stranger")
        cls.lab = make_lab(cls.owner, make_host(status=Host.Status.ONLINE))
        LabShare.objects.create(lab=cls.lab, user=cls.reader, access=LabShare.Access.READ)

    def test_write_access_is_needed(self) -> None:
        """A read share is a 403, a stranger a 404."""
        with self.assertRaises(Forbidden):
            LabLifecycle(self.reader).start(self.lab.pk)
        with self.assertRaises(NotFound):
            LabLifecycle(self.stranger).stop(self.lab.pk)

    def test_arguments_are_checked(self) -> None:
        """A wrong mode or a wrong image list is a 400 before anything runs."""
        with self.assertRaises(BadRequest):
            LabLifecycle(self.owner).stop(self.lab.pk, {"mode": "explode"})
        with self.assertRaises(BadRequest):
            LabLifecycle(self.owner).start(self.lab.pk, {"update_images": [1]})

    def test_refusal_is_a_conflict(self) -> None:
        """A lab with no node cannot start; a draft lab cannot resume: ``refused``, 409."""
        for call in (LabLifecycle(self.owner).start, LabLifecycle(self.owner).resume):
            with self.subTest(call=call.__name__), self.assertRaises(Conflict) as refused:
                call(self.lab.pk)
            self.assertEqual(refused.exception.code, "refused")
