"""Shared data of the API and MCP tests: an online host, a two-router lab and its users."""

from apps.accounts.roles import Role
from apps.api.tests.helpers import ApiClient, McpClient, make_token
from apps.labs.models import LabShare
from apps.labs.tests.helpers import make_user
from apps.operations.tests.test_labs import LabTestCase


class ApiFixture(LabTestCase):
    """alice owns the lab; bob reads it, carol writes it, vera (viewer) has a write share,
    sam sees nothing, root is an administrator. Each has a write token; ``reader`` is a read
    token of alice."""

    def setUp(self) -> None:
        """Create the users, their shares and their tokens."""
        super().setUp()
        self.bob = make_user("bob")
        self.carol = make_user("carol")
        self.vera = make_user("vera", Role.VIEWER)
        self.sam = make_user("sam")
        self.root = make_user("root", Role.ADMINISTRATOR)
        LabShare.objects.create(lab=self.lab, user=self.bob, access=LabShare.Access.READ)
        LabShare.objects.create(lab=self.lab, user=self.carol, access=LabShare.Access.WRITE)
        LabShare.objects.create(lab=self.lab, user=self.vera, access=LabShare.Access.WRITE)
        self.tokens = {
            name: make_token(getattr(self, name), name=f"{name}-agent")
            for name in ("user", "bob", "carol", "vera", "sam", "root")
        }
        self.reader_token = make_token(self.user, "read", name="alice-read")

    def api(self, who: str = "user") -> ApiClient:
        """Return an API client with the write token of ``who`` (``reader``: alice's read one)."""
        return ApiClient(self.reader_token if who == "reader" else self.tokens[who])

    def mcp(self, who: str = "user") -> McpClient:
        """Return an MCP client with the token of ``who``."""
        return McpClient(self.reader_token if who == "reader" else self.tokens[who])

    def lab_path(self, suffix: str = "") -> str:
        """Return ``labs/<id>`` of the lab, with ``suffix``."""
        return f"labs/{self.lab.pk}{suffix}"
