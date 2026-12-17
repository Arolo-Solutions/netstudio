"""The Pack and File lists of a request in the steps editor, rendered by the server."""

from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.services import packs
from apps.catalog.tests.images.factories import make_user
from apps.catalog.tests.test_packs import make_pack

URL = reverse("packs:step-file")


class StepFileTests(TestCase):
    """Packs offered, pack chosen, its files, the file of the step kept."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Two packs with files and an administrator."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.models = make_pack("Models")
        packs.put_file(cls.models, "model-a.json", b"{}")
        packs.put_file(cls.models, "model-b.json", b"{}")
        cls.mibs = make_pack("MIBs")
        packs.put_file(cls.mibs, "if-mib.txt", b"x")

    def setUp(self) -> None:
        """Sign in."""
        self.client.force_login(self.admin)

    def get(self, **query):
        """GET the partial with ``query``."""
        return self.client.get(URL, query, HTTP_HX_REQUEST="true")

    def test_pack_of_the_file(self) -> None:
        """The pack holding the step's file is chosen, its files listed, the file selected."""
        ids = f"{self.models.pk},{self.mibs.pk}"
        page = self.get(packs=ids, file="model-b.json")
        self.assertContains(page, f'<option value="{self.models.pk}" selected>Models</option>')
        self.assertContains(
            page,
            '<option value="model-b.json" data-content-type="application/json" selected>'
            "model-b.json</option>",
        )
        self.assertContains(page, 'aria-label="Content type" value="application/json"')
        self.assertNotContains(page, "if-mib.txt")
        self.assertContains(page, "data-as ", count=2)
        self.assertContains(page, f'name="packs" value="{self.mibs.pk},{self.models.pk}"')

    def test_other_pack_picked(self) -> None:
        """Picking a pack lists its files; a file of another pack is not kept."""
        ids = f"{self.models.pk},{self.mibs.pk}"
        page = self.get(packs=ids, pack=str(self.mibs.pk), file="model-b.json")
        self.assertContains(
            page, '<option value="if-mib.txt" data-content-type="text/plain">if-mib.txt</option>'
        )
        self.assertContains(page, 'aria-label="Content type" value=""')
        self.assertContains(page, '<option value="">Pick a file</option>')
        self.assertNotContains(page, "model-b.json")

    def test_only_the_packs_offered(self) -> None:
        """A pack not in ``packs`` is never listed; none offered says so and disables the files."""
        page = self.get(packs=str(self.mibs.pk), pack=str(self.models.pk))
        self.assertNotContains(page, "Models")
        self.assertContains(page, '<option value="if-mib.txt"', count=1)
        empty = self.get(packs="")
        self.assertContains(empty, "No pack applied")
        # The native select and the trigger of the File list.
        self.assertContains(empty, " disabled", count=2)

    def test_stored_content_type(self) -> None:
        """A content type stored on the step is shown as it is; the file's own otherwise."""
        page = self.get(packs=str(self.models.pk), file="model-a.json", content_type="text/x")
        self.assertContains(page, 'aria-label="Content type" value="text/x"')

    def test_editor_packs_carry_the_type(self) -> None:
        """The pack data of the editor gives each file its content type (the import step)."""
        data = packs.editor_packs(self.mibs)
        self.assertEqual(
            data[0]["files"], [{"name": "if-mib.txt", "size": 1, "content_type": "text/plain"}]
        )

    def test_administrators_only(self) -> None:
        """A lab user gets a 403, like on the pack pages."""
        self.client.force_login(make_user("lab", Role.LAB_USER))
        self.assertEqual(self.get(packs=str(self.models.pk)).status_code, 403)
