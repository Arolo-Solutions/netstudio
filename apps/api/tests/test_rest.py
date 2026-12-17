"""REST endpoints of ``/api/v1/``: the same access as the UI.

Every lab endpoint is checked for its access level: a user without access gets 404 (the lab
is not revealed, no IDOR), too low an access 403, a read token 403 on writes.
"""

from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile

from apps.api.tests.fixtures import ApiFixture
from apps.hosts.models import Host
from apps.labs.models import Lab, LabShare, NodeConfig, PortForward
from apps.labs.tests.topology_data import node
from apps.operations.models import Operation
from apps.operations.tests.test_labs import nodes_result, run_job

CLAB = """name: imported
topology:
  nodes:
    r1:
      kind: nokia_srlinux
      image: ghcr.io/nokia/srlinux:25.7.1
    r2:
      kind: nokia_srlinux
      image: ghcr.io/nokia/srlinux:25.7.1
  links:
    - endpoints: ["r1:e1-1", "r2:e1-1"]
"""


class LabReadTests(ApiFixture):
    """Lists and reads: what each user sees."""

    def test_list_by_user(self) -> None:
        """alice, bob, carol, vera and root see the lab with their access; sam sees nothing."""
        expected = {
            "user": "admin",
            "bob": "read",
            "carol": "write",
            "vera": "read",
            "root": "admin",
        }
        for who, access in expected.items():
            with self.subTest(who=who):
                data = self.api(who).get("labs").json()
                self.assertEqual(data["count"], 1)
                self.assertEqual(data["results"][0]["access"], access)
                self.assertEqual(data["results"][0]["node_count"], 2)
        self.assertEqual(self.api("sam").get("labs").json()["count"], 0)

    def test_pagination(self) -> None:
        """``page_size`` over 200 is refused; a page past the end is the last one."""
        self.assertEqual(self.api().get("labs", page_size=201).status_code, 400)
        data = self.api().get("labs", page=2, page_size=1).json()
        self.assertEqual((data["count"], data["page"], len(data["results"])), (1, 1, 1))

    def test_no_idor(self) -> None:
        """Every lab endpoint answers 404 to sam, as for a lab that does not exist."""
        paths = [
            "",
            "/topology",
            "/state",
            "/access",
            "/forwards",
            "/configs",
            "/git",
            "/operations",
            "/shares",
            "/clab.yml",
            "/export",
            "/nodes/spine1/configs/latest",
        ]
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.api("sam").get(self.lab_path(path)).status_code, 404)
                self.assertEqual(self.api().get(f"labs/999999{path}").status_code, 404)
        for method, path in (
            ("patch", ""),
            ("delete", ""),
            ("put", "/topology"),
            ("post", "/start"),
            ("post", "/extract"),
            ("post", "/duplicate"),
            ("put", "/shares"),
            ("post", "/forwards"),
        ):
            with self.subTest(method=method, path=path):
                response = self.api("sam").call(method, self.lab_path(path), {})
                self.assertEqual(response.status_code, 404)

    def test_detail_state_access(self) -> None:
        """The lab, its live state and its access information, for a reader."""
        client = self.api("bob")
        lab = client.get(self.lab_path()).json()
        self.assertEqual(lab["name"], self.lab.name)
        self.assertEqual({item["name"] for item in lab["nodes"]}, {"spine1", "leaf1"})
        self.assertEqual(len(lab["links"]), 1)
        state = client.get(self.lab_path("/state")).json()
        self.assertEqual(state["lab"]["state"], "draft")
        self.assertFalse(state["lab"]["live"])
        access = client.get(self.lab_path("/access")).json()
        self.assertEqual(access["host"]["name"], self.host.name)
        self.assertTrue(all("login" in row for row in access["logins"]))

    def test_topology_and_clab(self) -> None:
        """The stored payload (never a license text) and the generated file."""
        topology = self.api("bob").get(self.lab_path("/topology")).json()
        self.assertEqual(topology["expected_version"], self.lab.topology_version)
        self.assertEqual(len(topology["nodes"]), 2)
        response = self.api("bob").get(self.lab_path("/clab.yml"))
        self.assertIn(b"topology:", response.content)
        self.assertEqual(
            self.api("bob").get(self.lab_path("/export"))["Content-Type"], "application/zip"
        )

    def test_validate_stored_and_payload(self) -> None:
        """No body: the stored topology (read access); a payload needs write access."""
        self.assertTrue(self.api("bob").post(self.lab_path("/validate")).json()["ok"])
        payload = self.api().get(self.lab_path("/topology")).json()
        self.assertEqual(self.api("bob").post(self.lab_path("/validate"), payload).status_code, 403)
        payload["nodes"][0]["name"] = "Bad Name!"
        result = self.api("carol").post(self.lab_path("/validate"), payload).json()
        self.assertFalse(result["ok"])
        self.assertIn("verdict", result["summary"])
        self.assertNotIn("image_choices", result["summary"], "the studio's list only")

    def test_hosts_images_templates_by_role(self) -> None:
        """Administrators get hosts and images in full; lab users the dialog choices;
        viewers no hosts nor images; templates for every role."""
        admin = self.api("root").get("hosts").json()["results"][0]
        self.assertIn("facts", admin)
        self.assertIn("unmanaged_labs", admin)
        user = self.api().get("hosts").json()["results"][0]
        self.assertNotIn("facts", user)
        self.assertTrue(user["accepts_labs"])
        self.assertEqual(self.api("vera").get("hosts").status_code, 403)
        self.assertEqual(self.api("vera").get("images").status_code, 403)
        self.assertIn("registry", self.api("root").get("images").json()["results"][0])
        self.assertNotIn("registry", self.api().get("images").json()["results"][0])
        slugs = {row["slug"] for row in self.api("vera").get("templates").json()["results"]}
        self.assertIn("srl", slugs)
        self.assertEqual(self.api().get(f"hosts/{self.host.pk}").json()["name"], self.host.name)
        self.assertEqual(self.api().get("hosts/99999").status_code, 404)

    def test_operations_visibility(self) -> None:
        """A lab operation needs read access on the lab; a host operation is for admins."""
        lab_op = Operation.objects.filter(lab=self.lab).first()
        self.assertIsNotNone(lab_op)
        self.assertEqual(self.api("bob").get(f"operations/{lab_op.pk}").status_code, 200)
        self.assertEqual(self.api("sam").get(f"operations/{lab_op.pk}").status_code, 404)
        host_op = Operation.objects.create(kind=Operation.Kind.HOST_CHECK, host=self.host)
        self.assertEqual(self.api().get(f"operations/{host_op.pk}").status_code, 404)
        self.assertEqual(self.api("root").get(f"operations/{host_op.pk}").status_code, 200)
        page = self.api("bob").get(self.lab_path("/operations")).json()
        self.assertGreaterEqual(page["count"], 1)


class LabWriteTests(ApiFixture):
    """Writes: access levels, the forms' checks, the activity "via API token"."""

    def test_create_lab(self) -> None:
        """A lab user creates a draft lab on a host given by name; a viewer cannot."""
        response = self.api().post(
            "labs",
            {
                "name": "api-lab",
                "host": self.host.name,
                "tags": ["ospf"],
                "everyone_access": "read",
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        lab = Lab.objects.get(name="api-lab")
        self.assertEqual((lab.owner, lab.everyone_access, lab.tags), (self.user, "read", ["ospf"]))
        response = self.api("vera").post("labs", {"name": "nope", "host": self.host.pk})
        self.assertEqual(response.status_code, 403)
        response = self.api().post("labs", {"name": "api-lab", "host": self.host.pk})
        self.assertEqual(response.status_code, 422)
        self.assertIn("fields", response.json()["error"]["details"])

    def test_import_text_and_multipart(self) -> None:
        """A .clab.yml as JSON text, or as a multipart file; the dialog's size limit holds."""
        response = self.api().post("labs/import", {"text": CLAB, "host": self.host.pk})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["lab"]["node_count"], 2)
        upload = SimpleUploadedFile("lab.clab.yml", CLAB.encode())
        response = self.api().multipart(
            "labs/import", {"file": upload, "host": str(self.host.pk), "name": "imported-2"}
        )
        self.assertEqual(response.status_code, 201, response.content)
        response = self.api().post("labs/import", {"text": CLAB, "host": self.host.pk})
        self.assertEqual(response.status_code, 422)
        big = "#" * (1024 * 1024 + 1)
        upload = SimpleUploadedFile("big.clab.yml", big.encode())
        response = self.api().multipart("labs/import", {"file": upload, "host": self.host.pk})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.api("vera").post("labs/import", {"text": CLAB}).status_code, 403)

    def test_patch(self) -> None:
        """Write access changes the settings; a reader gets 403; the form checks the name."""
        response = self.api("carol").patch(
            self.lab_path(), {"description": "via API", "tags": ["a", "b"]}
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.lab.refresh_from_db()
        self.assertEqual((self.lab.description, self.lab.tags), ("via API", ["a", "b"]))
        self.assertEqual(self.api("bob").patch(self.lab_path(), {"name": "x"}).status_code, 403)
        self.assertEqual(
            self.api("vera").patch(self.lab_path(), {"name": "x"}).json()["error"]["code"],
            "viewer_read_only",
        )
        self.assertEqual(self.api().patch(self.lab_path(), {"name": "Bad name"}).status_code, 422)
        self.assertEqual(self.api().patch(self.lab_path(), {}).status_code, 400)

    def test_delete_needs_admin_access(self) -> None:
        """A write share cannot delete (403 lab_admin_only); the owner can."""
        response = self.api("carol").delete(self.lab_path())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "lab_admin_only")
        response = self.api().delete(self.lab_path())
        self.assertIn(response.status_code, (200, 202), response.content)
        self.assertFalse(Lab.objects.filter(pk=self.lab.pk).exists())

    def test_duplicate(self) -> None:
        """A write share with a lab user role duplicates, the copy is theirs; a reader cannot:
        the copy carries the node licenses."""
        response = self.api("carol").post(self.lab_path("/duplicate"), {"name": "copy-of"})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(Lab.objects.get(name="copy-of").owner.username, "carol")
        response = self.api("bob").post(self.lab_path("/duplicate"), {"name": "bob-copy"})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Lab.objects.filter(name="bob-copy").exists())
        self.assertEqual(self.api("vera").post(self.lab_path("/duplicate")).status_code, 403)

    def test_topology_save_and_conflict(self) -> None:
        """A save with the version read; a stale version is 409 conflict."""
        payload = self.api().get(self.lab_path("/topology")).json()
        payload["nodes"].append(node("new-9", "leaf2"))
        response = self.api("carol").put(self.lab_path("/topology"), payload)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("new-9", response.json()["ids"])
        response = self.api("carol").put(self.lab_path("/topology"), payload)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "conflict")
        self.assertEqual(self.api("bob").put(self.lab_path("/topology"), payload).status_code, 403)
        self.assertEqual(self.api().put(self.lab_path("/topology"), {"nodes": 3}).status_code, 400)

    def test_topology_text_fields(self) -> None:
        """A field may come typed or as the text the studio types; a value
        that cannot be read is a 422 with the issue on its field, not a 400."""
        payload = self.api().get(self.lab_path("/topology")).json()
        payload["nodes"][0]["env"] = {"A": 1}
        response = self.api("carol").put(self.lab_path("/topology"), payload)
        self.assertEqual(response.status_code, 422, response.content)
        issues = response.json()["error"]["details"]["errors"]
        self.assertIn(("env", "invalid_env"), [(i["field"], i["code"]) for i in issues])
        payload["nodes"][0]["env"] = "A=1\nB = two"
        payload["nodes"][0]["cpu"] = "1.5"
        response = self.api("carol").put(self.lab_path("/topology"), payload)
        self.assertEqual(response.status_code, 200, response.content)
        stored = response.json()["topology"]["nodes"][0]
        self.assertEqual((stored["env"], stored["cpu"]), ({"A": "1", "B": "two"}, 1.5))

    def test_start_and_activity_via_token(self) -> None:
        """A start through the API queues the operation, recorded "via API token"."""
        response = self.api("carol").post(self.lab_path("/start"))
        self.assertEqual(response.status_code, 202, response.content)
        data = response.json()["operation"]
        self.assertEqual(data["api_token"], "carol-agent")
        self.assertIn("via API token carol-agent", data["user"])
        operation = Operation.objects.get(pk=data["id"])
        self.assertEqual((operation.user, operation.api_token_name), (self.carol, "carol-agent"))
        # The lab page Activity tab says it too.
        self.client.force_login(self.user)
        page = self.client.get(f"/labs/{self.lab.pk}/?tab=activity")
        self.assertContains(page, "via API token carol-agent")
        # A second start is refused while the first runs.
        self.assertEqual(self.api().post(self.lab_path("/start")).status_code, 409)
        self.assertEqual(self.api("bob").post(self.lab_path("/start")).status_code, 403)

    def test_stop_extract_state_when_running(self) -> None:
        """A running lab: state lists the runtime states; extract and stop queue operations."""
        operation = self.start()
        for job in operation.jobs.order_by("sequence"):
            result = nodes_result(self.lab) if job.type.startswith("lab.") else {}
            if job.type == "images.ensure":
                result = {"images": []}
            run_job(job, result)
        state = self.api().get(self.lab_path("/state")).json()
        self.assertEqual(state["lab"]["state"], "running")
        self.assertTrue(all(row["runtime_state"] == "running" for row in state["nodes"]))
        response = self.api().post(self.lab_path("/extract"), {"node": "spine1"})
        self.assertEqual(response.status_code, 202, response.content)
        Operation.objects.filter(pk=response.json()["operation"]["id"]).update(status="failed")
        response = self.api().post(
            self.lab_path("/stop"), {"mode": "destroy", "extract_configs": False}
        )
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(self.api().post(self.lab_path("/stop"), {"mode": "x"}).status_code, 400)

    def test_extract_refused_on_draft(self) -> None:
        """Extraction of a draft lab is refused with 409."""
        response = self.api().post(self.lab_path("/extract"))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "refused")

    def test_forwards(self) -> None:
        """Add a rule by node name (host port allocated), list it, remove it."""
        response = self.api("carol").post(
            self.lab_path("/forwards"), {"node": "spine1", "node_port": 830, "protocol": "tcp"}
        )
        self.assertEqual(response.status_code, 201, response.content)
        rule = response.json()["forward"]
        self.assertIsNotNone(rule["host_port"])
        self.assertIn("netconf", rule["access"])
        rows = self.api("bob").get(self.lab_path("/forwards")).json()["results"]
        self.assertIn(rule["id"], [row["id"] for row in rows])
        response = self.api("carol").post(
            self.lab_path("/forwards"), {"node": "spine1", "node_port": 99999}
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            self.api("carol")
            .post(self.lab_path("/forwards"), {"node": "nope", "node_port": 22})
            .status_code,
            404,
        )
        response = self.api("carol").delete(self.lab_path(f"/forwards/{rule['id']}"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(PortForward.objects.filter(pk=rule["id"]).exists())
        other = Lab.objects.create(name="other", host=self.host, owner=self.sam)
        self.assertEqual(self.api("carol").delete(f"labs/{other.pk}/forwards/1").status_code, 404)

    def test_configs(self) -> None:
        """Upload a version (JSON or multipart), read it back, list the versions."""
        response = self.api("carol").post(
            self.lab_path("/nodes/spine1/configs"),
            {"content": "set / system name spine1\n", "comment": "api"},
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["config"]["version"], 1)
        again = self.api("carol").post(
            self.lab_path("/nodes/spine1/configs"), {"content": "set / system name spine1\n"}
        )
        self.assertEqual((again.status_code, again.json()["created"]), (200, False))
        upload = SimpleUploadedFile("leaf1.cfg", b"hostname leaf1\n")
        response = self.api().multipart(f"labs/{self.lab.pk}/nodes/leaf1/configs", {"file": upload})
        self.assertEqual(response.status_code, 201, response.content)
        config = self.api("bob").get(self.lab_path("/nodes/spine1/configs/latest")).json()
        self.assertEqual(config["content"], "set / system name spine1\n")
        self.assertEqual(
            self.api("bob").get(self.lab_path("/nodes/spine1/configs/1")).json()["version"], 1
        )
        self.assertEqual(
            self.api("bob").get(self.lab_path("/nodes/spine1/configs/7")).status_code, 404
        )
        listing = self.api("bob").get(self.lab_path("/configs")).json()
        self.assertEqual({row["node"] for row in listing["nodes"]}, {"spine1", "leaf1"})
        self.assertEqual(NodeConfig.objects.filter(node__lab=self.lab).count(), 2)
        self.assertEqual(
            self.api("bob")
            .post(self.lab_path("/nodes/spine1/configs"), {"content": "x"})
            .status_code,
            403,
        )

    def test_shares(self) -> None:
        """Read by any reader; replaced by admin access only, all or nothing."""
        shares = self.api("bob").get(self.lab_path("/shares")).json()
        self.assertEqual(len(shares["shares"]), 3)
        body = {
            "everyone_access": None,
            "shares": [{"target": f"user:{self.carol.pk}", "access": "admin"}],
        }
        self.assertEqual(self.api("carol").put(self.lab_path("/shares"), body).status_code, 403)
        response = self.api().put(self.lab_path("/shares"), body)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            list(self.lab.shares.values_list("user__username", "access")), [("carol", "admin")]
        )
        bad = {"shares": [{"target": "user:999999", "access": "read"}]}
        self.assertEqual(self.api().put(self.lab_path("/shares"), bad).status_code, 422)
        self.assertEqual(self.lab.shares.count(), 1)
        self.assertEqual(LabShare.objects.get(lab=self.lab).access, "admin")

    def test_admin_only_endpoints(self) -> None:
        """Maintenance, prune and image pull are for administrators."""
        for who in ("user", "carol"):
            with self.subTest(who=who):
                client = self.api(who)
                self.assertEqual(
                    client.post(
                        f"hosts/{self.host.pk}/maintenance", {"maintenance": True}
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    client.post(
                        f"hosts/{self.host.pk}/prune", {"types": ["build_cache"]}
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    client.post("images/pull", {"repository": "nginx"}).status_code, 403
                )
        response = self.api("root").post(f"hosts/{self.host.pk}/maintenance", {"maintenance": True})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Host.objects.get(pk=self.host.pk).maintenance)
        response = self.api("root").post(f"hosts/{self.host.pk}/prune", {"types": ["build_cache"]})
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(
            self.api("root").post(f"hosts/{self.host.pk}/prune", {"types": ["nope"]}).status_code,
            400,
        )

    def test_image_pull(self) -> None:
        """An administrator starts a pull from the default registry (``start_pull`` mocked)."""
        from apps.catalog.models import Image, Registry

        Registry.objects.get_or_create(
            name="Docker Hub", defaults={"url": "registry-1.docker.io", "is_default": True}
        )
        with mock.patch("apps.catalog.images.services.crud.start_pull") as start:
            start.return_value = Image.objects.first()
            response = self.api("root").post("images/pull", {"repository": "nginx", "tag": "1.29"})
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(start.call_args.args[0].tag, "1.29")


class BodyLimitTests(ApiFixture):
    """Bodies are read with the cap of their endpoint, not Django's 2.5 MB everywhere."""

    def test_import_and_config_take_large_json(self) -> None:
        """A 3 MB JSON body reaches the import form (its own limit answers) and the upload."""
        big = CLAB + "#" * (3 * 1024 * 1024) + "\n"
        response = self.api().post("labs/import", {"text": big, "host": self.host.pk})
        self.assertEqual(response.status_code, 422)
        self.assertIn("1 MB", json_dumps(response.json()))
        content = "x" * (3 * 1024 * 1024)
        response = self.api().post(self.lab_path("/nodes/spine1/configs"), {"content": content})
        self.assertEqual(response.status_code, 201, response.content[:200])

    def test_over_the_cap(self) -> None:
        """Over the cap of the endpoint: 413 too_large, before the body is read."""
        from apps.api.views import rest

        with mock.patch.object(rest.LabImportView, "body_limit", 1000):
            response = self.api().post("labs/import", {"text": "#" * 2000, "host": 1})
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json()["error"]["code"], "too_large")
        payload = {"nodes": [], "links": [], "pad": "x" * (3 * 1024 * 1024)}
        self.assertEqual(self.api().put(self.lab_path("/topology"), payload).status_code, 413)


def json_dumps(data) -> str:
    """Return ``data`` as JSON text."""
    import json

    return json.dumps(data)


class EdgeTests(ApiFixture):
    """Review items: log tail 0, atomic PATCH, huge page, HEAD."""

    def test_log_lines_zero(self) -> None:
        """``?log_lines=0`` returns no log line, not the whole log."""
        operation = Operation.objects.filter(lab=self.lab).first()
        operation.append_log(["one", "two"])
        data = self.api().get(f"operations/{operation.pk}", log_lines=0).json()
        self.assertEqual(data["log"], [])
        self.assertTrue(data["log_truncated"])
        data = self.api().get(f"operations/{operation.pk}", log_lines=1).json()
        self.assertEqual([line["text"] for line in data["log"]], ["two"])

    def test_patch_is_atomic(self) -> None:
        """A refused network part leaves the name and description unchanged."""
        name = self.lab.name
        response = self.api().patch(
            self.lab_path(), {"name": "renamed", "description": "x", "mgmt_network": "999999"}
        )
        self.assertEqual(response.status_code, 422)
        self.lab.refresh_from_db()
        self.assertEqual((self.lab.name, self.lab.description), (name, ""))
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.RUNNING)
        response = self.api().patch(self.lab_path(), {"description": "y", "mgmt_outbound": False})
        self.assertEqual(response.status_code, 409)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.description, "")

    def test_huge_page(self) -> None:
        """A page past the end is the last page; a huge number is no server error."""
        data = self.api().get("labs", page=10**30, page_size=1).json()
        self.assertEqual((data["page"], len(data["results"])), (1, 1))
        result = self.mcp().tool("list_labs", page=10**18)
        self.assertEqual(result["structuredContent"]["page"], 1)

    def test_head(self) -> None:
        """HEAD answers as GET on the read endpoints, also with a read token."""
        client = self.api("reader")
        response = client.client.head("/api/v1/me", headers=client.headers())
        self.assertEqual(response.status_code, 200)
        response = client.client.head(
            f"/api/v1/{self.lab_path('/start')}", headers=client.headers()
        )
        self.assertEqual(response.status_code, 405)
