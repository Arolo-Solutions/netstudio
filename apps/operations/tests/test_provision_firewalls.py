"""Firewall provisioning by packs.

A pack section per node template (``templates.fortigate``) runs against each node of that
template before the stack steps, in the job of the stack instance; what it keeps (the API
token) is stored on the node; ``foreach firewalls`` gives the stack the firewalls and their
tokens.
"""

import base64
import json

from apps.catalog.models import PackVersion, Template
from apps.catalog.tests.helpers import make_template
from apps.labs.models import LabPack, Node
from apps.labs.tests.helpers import make_node
from apps.operations.models import Operation
from apps.operations.services.provision import (
    KEY_DONE,
    build_payload,
    firewalls_of,
    provision,
)
from apps.operations.tests.test_provision import ProvisionTestCase, run

FGT_SECTION = {
    "api": {"url": "https://${node:mgmt_ip}", "insecure_tls": True},
    "steps": [
        {
            "type": "cli",
            "name": "Its token",
            "commands": ["execute api-user generate-key maestro-api"],
            "answers": [{"prompt": "administrator password:", "send": "${node:password}"}],
            "keep": [{"from": "regex:New API key: (\\S+)", "name": "token", "secret": True}],
        },
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v2/monitor/system/vmlicense/upload",
            "skip_if_empty": "${node:license}",
            "auth": "Bearer ${capture:token}",
            "body": '{"file_content": ${nodejson:license_b64}}',
        },
    ],
}
PAN_SECTION = {
    "api": {"url": "https://${node:mgmt_ip}", "insecure_tls": True},
    "steps": [
        {
            "type": "http",
            "path": "/api/?type=keygen&user=${node:username}&password=${node:password}",
            "keep": [{"from": "xpath:/response/result/key", "name": "token", "secret": True}],
        }
    ],
}
LICENSE = "-----BEGIN FGT VM LICENSE-----\nabc\n-----END FGT VM LICENSE-----\n"
TOKEN = "fgt-token-" + "x" * 20


class FirewallTestCase(ProvisionTestCase):
    """The lab of ``ProvisionTestCase`` with a FortiGate (a license) and a PA-VM; its pack gets
    a FortiGate and a PAN-OS section."""

    def setUp(self) -> None:
        """Two firewalls with a management address; template sections on the pack."""
        super().setUp()
        fortigate = make_template(
            "FortiGate",
            Template.Category.FIREWALL,
            Template.Kind.FORTINET_FORTIGATE,
            "fgt:7.6",
            vendor="Fortinet",
            slug="fortigate",
        )
        panos = make_template(
            "Palo Alto PAN-OS",
            Template.Category.FIREWALL,
            Template.Kind.PALOALTO_PANOS,
            "pan:11",
            vendor="Palo Alto",
            slug="panos",
            credentials_hint="admin / Admin@123",
        )
        self.fgt = make_node(
            self.lab, fortigate, "fw-fgt", mgmt_ipv4="172.20.3.40", credentials_username="admin"
        )
        self.fgt.credentials_password = "Fgt#Password-1"
        self.fgt.set_license(LICENSE, "FGVM.lic")
        self.fgt.save()
        self.pan = make_node(self.lab, panos, "fw-pan", mgmt_ipv4="172.20.3.41")
        link = LabPack.objects.get(lab=self.lab)
        PackVersion.objects.filter(pack=link.pack).update(
            template_sections={"fortigate": FGT_SECTION, "panos": PAN_SECTION}
        )


class NodePhaseTests(FirewallTestCase):
    """The ``nodes`` of the payload: one phase per node of a template with a section."""

    def test_phases_resolved_for_each_node(self) -> None:
        """Address, login, license, base URL resolved by Django; the daemon's kept as they are."""
        payload, mask = build_payload(self.instance)
        fgt, pan = payload["nodes"]
        self.assertEqual(
            {k: fgt[k] for k in ("name", "kind", "address", "username", "password", "base_url")},
            {
                "name": "fw-fgt",
                "kind": "fortinet_fortigate",
                "address": "172.20.3.40",
                "username": "admin",
                "password": "Fgt#Password-1",
                "base_url": "https://172.20.3.40",
            },
        )
        self.assertTrue(fgt["insecure_tls"])
        # The phase first waits for the node to be healthy (a booting VM does not answer).
        self.assertEqual((fgt["container"], fgt["ready_timeout"]), ("clab-lab1-fw-fgt", 1200))
        self.assertEqual(fgt["captured"], {})
        cli, upload = fgt["steps"]
        self.assertEqual(cli["answers"][0]["send"], "Fgt#Password-1")
        self.assertEqual(upload["skip_if_empty"], LICENSE)
        self.assertEqual(upload["auth"], "Bearer ${capture:token}")
        b64 = base64.b64encode(LICENSE.encode()).decode()
        self.assertEqual(json.loads(upload["body"]), {"file_content": b64})
        self.assertEqual(
            (pan["name"], pan["username"], pan["password"]), ("fw-pan", "admin", "Admin@123")
        )
        self.assertIn("user=admin&password=Admin@123", pan["steps"][0]["path"])
        for secret in ("Fgt#Password-1", "Admin@123", LICENSE, b64):
            self.assertIn(secret, mask)

    def test_group_and_example_stay_out_of_the_phases(self) -> None:
        """A template section's ``group`` and ``example`` (NetStudio only) are not sent."""
        section = json.loads(json.dumps(FGT_SECTION))
        for step in section["steps"]:
            step["group"] = "Token and license"
        section["steps"][1]["example"] = "{}"
        link = LabPack.objects.get(lab=self.lab)
        PackVersion.objects.filter(pack=link.pack).update(
            template_sections={"fortigate": section, "panos": PAN_SECTION}
        )
        payload, _ = build_payload(self.instance)
        steps = payload["nodes"][0]["steps"]
        self.assertEqual([s["type"] for s in steps], ["cli", "http"])
        self.assertFalse(any({"group", "example"} & set(step) for step in steps))

    def test_a_node_without_license_gets_an_empty_one(self) -> None:
        """skip_if_empty then skips the upload on the daemon."""
        self.fgt.set_license("", "")
        self.fgt.save()
        payload, _ = build_payload(self.instance)
        upload = payload["nodes"][0]["steps"][1]
        self.assertEqual(upload["skip_if_empty"], "")
        self.assertEqual(json.loads(upload["body"]), {"file_content": ""})

    def test_a_completed_phase_is_not_run_again(self) -> None:
        """A node whose phase completed is left out; its token still reaches the firewalls."""
        self.fgt.set_provision_state({"token": TOKEN, KEY_DONE: "2026-11-18T06:00:00"})
        self.fgt.save()
        payload, mask = build_payload(self.instance)
        self.assertEqual([phase["name"] for phase in payload["nodes"]], ["fw-pan"])
        self.assertEqual(payload["firewalls"][0]["token"], TOKEN)
        self.assertIn(TOKEN, mask)

    def test_a_node_without_address_or_section_has_no_phase(self) -> None:
        Node.objects.filter(pk=self.pan.pk).update(mgmt_ipv4=None)
        PackVersion.objects.filter(pack=LabPack.objects.get(lab=self.lab).pack).update(
            template_sections={"fortigate": FGT_SECTION}
        )
        payload, _ = build_payload(self.instance)
        self.assertEqual([phase["name"] for phase in payload["nodes"]], ["fw-fgt"])

    def test_kept_values_of_an_earlier_failed_run_are_sent(self) -> None:
        self.fgt.set_provision_state({"token": TOKEN})
        self.fgt.save()
        payload, _ = build_payload(self.instance)
        self.assertEqual(payload["nodes"][0]["captured"], {"token": TOKEN})


class FirewallsTests(FirewallTestCase):
    """``firewalls``: what ``foreach firewalls`` loops over."""

    def test_fields(self) -> None:
        self.assertEqual(
            firewalls_of(self.lab),
            [
                {
                    "name": "fw-fgt",
                    "mgmt_ip": "172.20.3.40",
                    "kind": "fortinet_fortigate",
                    "vendor": "Fortinet",
                    "netos": "fortios",
                    "scope": "root",
                    "token": "",
                },
                {
                    "name": "fw-pan",
                    "mgmt_ip": "172.20.3.41",
                    "kind": "paloalto_panos",
                    "vendor": "Palo Alto",
                    "netos": "panos",
                    "scope": "vsys1",
                    "token": "",
                },
            ],
        )


class NodeResultTests(FirewallTestCase):
    """The ``nodes`` of the result: kept values on the node, encrypted; the job keeps names."""

    def result(self, status: str = "ok") -> dict:
        return {
            "steps": [{"index": "fw-fgt.1", "name": "Its token", "status": "ok", "item": "fw-fgt"}],
            "captured": {},
            "nodes": [
                {"name": "fw-fgt", "status": status, "captured": {"token": TOKEN}},
                {"name": "gone", "status": "ok", "captured": {"token": "x"}},
            ],
        }

    def test_a_phase_that_ended_ok_is_stored_done(self) -> None:
        operation = provision(self.instance, self.owner)
        job = run(operation, "succeeded", self.result())
        job.refresh_from_db()
        self.assertEqual(
            job.result["nodes"],
            [{"name": "fw-fgt", "status": "ok", "kept": ["token"]},
             {"name": "gone", "status": "ok", "kept": ["token"]}],
        )  # fmt: skip
        self.assertNotIn(TOKEN, json.dumps(job.result))
        self.assertNotIn(TOKEN, Operation.objects.get(pk=operation.pk).log)
        node = Node.objects.get(pk=self.fgt.pk)
        self.assertNotIn(TOKEN, node.provision_state_encrypted)
        state = node.get_provision_state()
        self.assertEqual(state["token"], TOKEN)
        self.assertIn(KEY_DONE, state)

    def test_a_failed_phase_keeps_its_values_not_done(self) -> None:
        operation = provision(self.instance, self.owner)
        run(operation, "failed", self.result("failed"), "node fw-fgt: step 2 failed")
        state = Node.objects.get(pk=self.fgt.pk).get_provision_state()
        self.assertEqual(state, {"token": TOKEN})
