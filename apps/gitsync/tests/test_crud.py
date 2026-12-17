"""``GitCrud``: commit, push and pull for the Git dialogs, the REST API and the MCP tools."""

from django.test import TestCase

from apps.core.errors import Conflict, Forbidden, NotFound
from apps.gitsync.services.crud import GitCrud
from apps.gitsync.tests.helpers import link
from apps.hosts.models import Host
from apps.labs.models import LabShare
from apps.labs.tests.helpers import make_host, make_lab, make_user


class GitCrudTests(TestCase):
    """Access, and the refusals before anything is started."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An owner, a reader and a lab without a repository."""
        cls.owner = make_user("owner")
        cls.reader = make_user("reader")
        cls.stranger = make_user("stranger")
        cls.lab = make_lab(cls.owner, make_host(status=Host.Status.ONLINE))
        LabShare.objects.create(lab=cls.lab, user=cls.reader, access=LabShare.Access.READ)

    def test_write_access_is_needed(self) -> None:
        """A read share is a 403, a stranger a 404."""
        with self.assertRaises(Forbidden):
            GitCrud(self.reader).push(self.lab.pk)
        with self.assertRaises(NotFound):
            GitCrud(self.stranger).push(self.lab.pk)

    def test_not_linked(self) -> None:
        """Without a repository every command is a 409 ``not_linked``."""
        crud = GitCrud(self.owner)
        for call in (lambda: crud.push(self.lab.pk), lambda: crud.pull(self.lab.pk, {})):
            with self.assertRaises(Conflict) as refused:
                call()
            self.assertEqual(refused.exception.code, "not_linked")

    def test_read_only_repository_refuses_push(self) -> None:
        """A repository NetStudio cannot write to refuses a push at once."""
        link(self.lab, "https://git.example.com/lab.git", can_push=False)
        with self.assertRaises(Conflict) as refused:
            GitCrud(self.owner).push(self.lab.pk)
        self.assertEqual(refused.exception.code, "read_only_repository")
