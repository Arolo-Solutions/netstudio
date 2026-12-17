"""``ShareCrud``: the shares of a lab for the UI, the REST API and the MCP tools."""

from django.test import TestCase

from apps.core.errors import BadRequest, Forbidden, Invalid, NotFound
from apps.hosts.models import Host
from apps.labs.models import LabShare
from apps.labs.services.share_crud import ShareCrud
from apps.labs.tests.helpers import make_host, make_lab, make_user


class ShareCrudTests(TestCase):
    """Who reads and who changes the shares, and what is refused."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An owner, a writer with a write share, a candidate and a lab."""
        cls.owner = make_user("owner")
        cls.writer = make_user("writer")
        cls.candidate = make_user("candidate")
        cls.lab = make_lab(cls.owner, make_host(status=Host.Status.ONLINE))
        cls.share = LabShare.objects.create(
            lab=cls.lab, user=cls.writer, access=LabShare.Access.WRITE
        )

    def test_read_needs_read_access_change_needs_admin(self) -> None:
        """A write share reads the shares but cannot change them (``lab_admin_only``)."""
        _, shares = ShareCrud(self.writer).list(self.lab.pk)
        self.assertEqual([share.pk for share in shares], [self.share.pk])
        with self.assertRaises(Forbidden) as refused:
            ShareCrud(self.writer).add(self.lab.pk, {"target": f"user:{self.candidate.pk}"})
        self.assertEqual(refused.exception.code, "lab_admin_only")
        with self.assertRaises(NotFound):
            ShareCrud(self.candidate).list(self.lab.pk)

    def test_add_set_access_remove(self) -> None:
        """The owner adds a share, changes its level and removes it."""
        crud = ShareCrud(self.owner)
        share = crud.add(self.lab.pk, {"target": f"user:{self.candidate.pk}", "access": "read"})
        self.assertEqual(share.access, "read")
        crud.set_access(self.lab.pk, share.pk, {"access": "admin"})
        share.refresh_from_db()
        self.assertEqual(share.access, "admin")
        self.assertEqual(crud.remove(self.lab.pk, share.pk), "candidate")
        self.assertFalse(LabShare.objects.filter(pk=share.pk).exists())

    def test_refusals_carry_the_form(self) -> None:
        """A user already shared, or a missing target, is a 422 with the form for the panel."""
        crud = ShareCrud(self.owner)
        with self.assertRaises(Invalid) as twice:
            crud.add(self.lab.pk, {"target": f"user:{self.writer.pk}", "access": "read"})
        self.assertIn("target", twice.exception.form.errors)
        with self.assertRaises(Invalid) as empty:
            crud.add(self.lab.pk, {"access": "read"})
        self.assertEqual(empty.exception.message, "Pick a user or a team.")
        with self.assertRaises(NotFound):
            crud.remove(self.lab.pk, "nope")

    def test_mode_follows_everyone_access(self) -> None:
        """``everyone_access`` opens the lab to everyone; empty goes back to the selected."""
        crud = ShareCrud(self.owner)
        self.assertEqual(crud.set_mode(self.lab.pk, {"everyone_access": "write"}), "write")
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.everyone_access, "write")
        self.assertEqual(crud.set_mode(self.lab.pk, {"everyone_access": ""}), "")
        with self.assertRaises(Invalid):
            crud.set_mode(self.lab.pk, {"mode": "all"})

    def test_replace_is_all_or_nothing(self) -> None:
        """Shares not listed go; a refused target leaves the shares as they were."""
        crud = ShareCrud(self.owner)
        crud.replace(
            self.lab.pk, {"shares": [{"target": f"user:{self.candidate.pk}", "access": "read"}]}
        )
        self.assertEqual(
            list(self.lab.shares.values_list("user__username", flat=True)), ["candidate"]
        )
        with self.assertRaises(Invalid):
            crud.replace(self.lab.pk, {"shares": [{"target": "user:99999"}]})
        self.assertEqual(self.lab.shares.count(), 1)
        with self.assertRaises(BadRequest):
            crud.replace(self.lab.pk, {"everyone_access": "root"})
