"""The chunked upload in REST, on ``UploadCrud``, the service of the uploader of the Images page:
start, send the chunks in order, follow the verification, cancel."""

import hashlib
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from django.test import TestCase, override_settings

from apps.accounts.roles import Role
from apps.api.models import ApiToken
from apps.api.tests.helpers import ApiClient, McpClient, make_token
from apps.catalog.images.services import upload as service
from apps.catalog.models import ImageUpload
from apps.catalog.tests.images.factories import make_user

DATA = b"vendor disk image bytes"


class UploadApiTests(TestCase):
    """An image store per test, an administrator and a lab user with tokens."""

    def setUp(self) -> None:
        """The store, the users and their tokens."""
        store = Path(tempfile.mkdtemp(prefix="ns-test-store-"))
        self.addCleanup(shutil.rmtree, store, True)
        settings = override_settings(IMAGE_STORE=store)
        settings.enable()
        self.addCleanup(settings.disable)
        self.admin = make_user("root", Role.ADMINISTRATOR)
        self.api = ApiClient(make_token(self.admin))
        self.reader = ApiClient(make_token(self.admin, ApiToken.Scope.READ, name="read"))
        self.lab = ApiClient(make_token(make_user("lab", Role.LAB_USER)))

    def start(self, client=None, **body) -> object:
        """``POST /images/uploads`` of a vendor file of ``DATA``."""
        values = {"filename": "disk.qcow2", "size_bytes": len(DATA), "purpose": "vendor_file"}
        return (client or self.api).post("images/uploads", {**values, **body})

    def chunk(self, upload_id: int, offset: int, data: bytes, client=None):
        """``PUT .../chunk?offset=`` with ``data`` as the raw body."""
        client = client or self.api
        return client.client.put(
            f"/api/v1/images/uploads/{upload_id}/chunk?offset={offset}",
            data,
            content_type="application/octet-stream",
            headers=client.headers(),
        )

    def test_protocol(self) -> None:
        """Start, two chunks in order, the verification: done with its SHA-256."""
        with mock.patch.object(service, "CHUNK_SIZE", 12):
            response = self.start()
        self.assertEqual(response.status_code, 201, response.content)
        state = response.json()
        self.assertEqual((state["chunk_size"], state["received_bytes"]), (12, 0))
        upload_id = state["id"]
        resumed = self.start()
        self.assertEqual((resumed.status_code, resumed.json()["id"]), (200, upload_id))
        first = self.chunk(upload_id, 0, DATA[:12])
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json()["received_bytes"], 12)
        wrong = self.chunk(upload_id, 0, DATA[:12])
        self.assertEqual(wrong.status_code, 409)
        self.assertEqual(wrong.json()["error"]["details"]["received_bytes"], 12)
        with self.captureOnCommitCallbacks():
            last = self.chunk(upload_id, 12, DATA[12:])
        self.assertEqual(last.status_code, 200, last.content)
        self.assertEqual(last.json()["status"], "verifying")
        service.run_verify(upload_id)
        done = self.api.get(f"images/uploads/{upload_id}").json()
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["sha256"], hashlib.sha256(DATA).hexdigest())

    def test_refused(self) -> None:
        """A name refused (422), a read token and a lab user (403), a chunk too long (400), a
        cancel; the archive a build host sends back is not reachable (404)."""
        bad = self.start(filename="disk.exe")
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(self.start(self.reader).status_code, 403)
        self.assertEqual(self.start(self.lab).json()["error"]["code"], "admin_only")
        self.assertEqual(self.start(purpose="build_output").status_code, 400)
        upload_id = self.start().json()["id"]
        self.assertEqual(self.chunk(upload_id, 0, DATA, self.reader).status_code, 403)
        too_long = self.chunk(upload_id, 0, DATA + b"x")
        self.assertEqual(too_long.status_code, 400)
        no_offset = self.api.client.put(
            f"/api/v1/images/uploads/{upload_id}/chunk", DATA, headers=self.api.headers()
        )
        self.assertEqual(no_offset.status_code, 400)
        output = service.new_upload("out.tar", 10, self.admin, ImageUpload.Purpose.BUILD_OUTPUT)
        self.assertEqual(self.api.get(f"images/uploads/{output.pk}").status_code, 404)
        self.assertEqual(self.chunk(output.pk, 0, b"0123456789").status_code, 404)
        cancelled = self.api.delete(f"images/uploads/{upload_id}")
        self.assertEqual(cancelled.json(), {"cancelled": "disk.qcow2"})
        self.assertEqual(self.api.get(f"images/uploads/{upload_id}").status_code, 404)

    def test_no_upload_tool(self) -> None:
        """No MCP tool takes a file: the tool list has no upload."""
        tools = McpClient(self.api.token).rpc("tools/list").json()["result"]["tools"]
        self.assertFalse([tool["name"] for tool in tools if "upload" in tool["name"]])
