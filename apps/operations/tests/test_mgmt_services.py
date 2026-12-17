"""Tests of the run that enables the management services after a start."""

from apps.catalog.models import TemplateService
from apps.labs.models import Lab, Node, PortForward
from apps.operations.lab_results import end_lab_operation
from apps.operations.models import Job, Operation
from apps.operations.service_results import end_services
from apps.operations.services import (
    LabBusy,
    pause_lab,
    restart_node,
    start_node,
    stop_lab,
    stop_node,
)
from apps.operations.services.deploy_files import daemon_payload
from apps.operations.services.jobs import claim_job
from apps.operations.services.labs import (
    extract_configs,
    restart_nodes,
    start_nodes,
    stop_nodes,
)
from apps.operations.services.mgmt_services import RETRY, enable_services, enable_steps
from apps.operations.services.provision import provision
from apps.operations.tests.test_provision import ProvisionTestCase, run


class MgmtServicesTestCase(ProvisionTestCase):
    """The running lab of the provisioning tests; its router ``pe1`` (SR Linux) forwards gNMI
    and SSH; gNMI has two enable lines, SSH none, NETCONF one but is not forwarded."""

    def setUp(self) -> None:
        super().setUp()
        template = self.router.template
        template.services.all().delete()
        TemplateService.objects.bulk_create(
            [
                TemplateService(template=template, service="ssh", port=22),
                TemplateService(
                    template=template,
                    service="gnmi",
                    port=57400,
                    enable='sr_cli -ec "set / system gnmi-server admin-state enable"\n\n'
                    "sr_cli -ec 'save startup'",
                ),
                TemplateService(
                    template=template, service="netconf", port=830, enable="sr_cli -ec netconf"
                ),
            ]
        )
        for port in (22, 57400):
            PortForward.objects.create(
                lab=self.lab,
                node=self.router,
                node_port=port,
                protocol="tcp",
                host_port=20000 + port % 1000,
            )

    def start(self, status: str = Operation.Status.SUCCEEDED) -> Operation:
        """A lab start that ended with ``status``, passed to the end handler."""
        start = Operation.objects.create(
            kind=Operation.Kind.LAB_START, host=self.host, lab=self.lab, status=status
        )
        end_lab_operation(start)
        return start


class EnableStepsTests(MgmtServicesTestCase):
    """Which nodes, services and lines the run holds."""

    def test_forwarded_services_with_commands_only(self) -> None:
        """A wait for the container, then one exec per non-empty line of gNMI; SSH has no
        commands and NETCONF is not forwarded."""
        steps = enable_steps(self.lab, "lab1")
        self.assertEqual(
            [(step["type"], step["name"]) for step in steps],
            [("wait", "pe1: ready"), ("exec", "pe1: gNMI"), ("exec", "pe1: gNMI")],
        )
        wait, first, second = steps
        self.assertEqual((wait["container"], wait["timeout"]), ("clab-lab1-pe1", 900))
        self.assertEqual(
            first["cmd"],
            [
                "sh",
                "-c",
                RETRY,
                "netstudio",
                'sr_cli -ec "set / system gnmi-server admin-state enable"',
            ],
        )
        self.assertEqual(second["cmd"][-1], "sr_cli -ec 'save startup'")
        self.assertTrue(first["allow_failure"])
        self.assertEqual(enable_steps(self.lab, "lab1-old")[0]["container"], "clab-lab1-old-pe1")

    def test_rule_pending_removal_or_node_off_the_network(self) -> None:
        """A forward pending removal does not count; a node off the management network has
        none."""
        PortForward.objects.filter(node=self.router, node_port=57400).update(
            status=PortForward.Status.PENDING_REMOVE
        )
        self.assertEqual(enable_steps(self.lab, "lab1"), [])
        PortForward.objects.filter(node=self.router).update(status=PortForward.Status.DEPLOYED)
        Node.objects.filter(pk=self.router.pk).update(mgmt_on=False)
        self.assertEqual(enable_steps(self.lab, "lab1"), [])

    def test_nothing_to_enable_queues_nothing(self) -> None:
        """No service with commands: no operation."""
        TemplateService.objects.update(enable="")
        self.assertIsNone(enable_services(self.lab))


class ChainTests(MgmtServicesTestCase):
    """A start enables the services first, then provisions the tools."""

    def test_start_enables_then_provisions(self) -> None:
        """The services run is queued at the end of the start, the provisioning after it; a
        line that still failed is named in the log, the run still ends the chain."""
        self.start(Operation.Status.FAILED)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.SERVICES_ENABLE).exists())
        self.start()
        services = Operation.objects.get(kind=Operation.Kind.SERVICES_ENABLE)
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).exists())
        payload = daemon_payload(services.jobs.get().payload)
        self.assertEqual((payload["lab"], payload["instance"]), ("lab1", "management services"))
        self.assertEqual(len(payload["steps"]), 3)
        self.assertIn("pe1", services.log)
        steps = [
            {"index": "1", "name": "pe1: ready", "status": "ok"},
            {"index": "2", "name": "pe1: gNMI", "status": "ok", "detail": "exit 1, allowed"},
            {"index": "3", "name": "pe1: gNMI", "status": "ok"},
        ]
        run(services, "succeeded", {"steps": steps, "captured": {}})
        services.refresh_from_db()
        end_services(services)
        services.refresh_from_db()
        self.assertIn("Not enabled after 10 minutes", services.log)
        self.assertEqual(services.summary, "Not enabled: pe1: gNMI.")
        from apps.operations.services.activity import operation_steps

        self.assertEqual(
            [step.label for step in operation_steps(services)], ["Checks", "Enable on the nodes"]
        )
        self.assertIn("pe1: gNMI", services.log)
        self.assertEqual(Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).count(), 1)

    def test_no_service_provisions_at_once(self) -> None:
        """Without a service to enable, the start provisions the tools directly."""
        TemplateService.objects.update(enable="")
        self.start()
        self.assertFalse(Operation.objects.filter(kind=Operation.Kind.SERVICES_ENABLE).exists())
        self.assertEqual(Operation.objects.filter(kind=Operation.Kind.TOOL_PROVISION).count(), 1)


class InterruptTests(MgmtServicesTestCase):
    """Stop, Pause and Restart node cancel the automatic runs that follow a start: a
    node that never becomes healthy must not hold the lab."""

    def held_services(self) -> Operation:
        """The services run of a start, its job claimed by the daemon."""
        self.start()
        services = Operation.objects.get(kind=Operation.Kind.SERVICES_ENABLE)
        claim_job(self.host, services.jobs.get().pk)
        return services

    def assert_cancelled(self, operation: Operation, reason: str) -> None:
        """The run ended cancelled, its job failed so that the daemon stops it."""
        operation.refresh_from_db()
        self.assertEqual(operation.status, Operation.Status.CANCELLED)
        self.assertEqual(operation.summary, reason)
        job = operation.jobs.get()
        self.assertEqual(job.status, Job.Status.FAILED)
        self.assertEqual(job.error, reason)
        self.assertFalse(
            Operation.objects.filter(
                kind=Operation.Kind.TOOL_PROVISION, status__in=Operation.ACTIVE_STATUSES
            ).exists(),
            "the automatic chain ends",
        )

    def test_stop_cancels_the_services_run(self) -> None:
        services = self.held_services()
        stop = stop_lab(self.lab, self.owner)
        self.assert_cancelled(services, "Cancelled by a stop.")
        self.assertEqual(stop.kind, Operation.Kind.LAB_STOP)
        self.lab.refresh_from_db()
        self.assertEqual(self.lab.state, Lab.State.STOPPING)

    def test_pause_cancels_the_services_run(self) -> None:
        services = self.held_services()
        pause_lab(self.lab, self.owner)
        self.assert_cancelled(services, "Cancelled by a pause.")

    def test_restart_node_cancels_the_services_run(self) -> None:
        services = self.held_services()
        restart = restart_node(self.lab, self.router, self.owner)
        self.assert_cancelled(services, "Cancelled by a restart of pe1.")
        self.assertEqual(restart.kind, Operation.Kind.NODE_RESTART)

    def test_restart_of_several_nodes_cancels_the_services_run(self) -> None:
        services = self.held_services()
        restart_nodes(self.lab, [self.router], self.owner)
        self.assert_cancelled(services, "Cancelled by a restart of pe1.")

    def test_stop_cancels_the_automatic_provisioning(self) -> None:
        TemplateService.objects.update(enable="")
        self.start()
        auto = Operation.objects.get(kind=Operation.Kind.TOOL_PROVISION)
        self.assertTrue(auto.options["auto"])
        claim_job(self.host, auto.jobs.get().pk)
        stop_lab(self.lab, self.owner)
        self.assert_cancelled(auto, "Cancelled by a stop.")

    def test_a_provisioning_started_by_hand_still_refuses(self) -> None:
        manual = provision(self.instance, self.owner)
        with self.assertRaisesMessage(LabBusy, "Provision tool is in progress"):
            stop_lab(self.lab, self.owner)
        with self.assertRaisesMessage(LabBusy, "Provision tool is in progress"):
            restart_node(self.lab, self.router, self.owner)
        manual.refresh_from_db()
        self.assertEqual(manual.status, Operation.Status.QUEUED)

    def running_router(self) -> None:
        Node.objects.filter(pk=self.router.pk).update(
            runtime_state=Node.RuntimeState.RUNNING, user_stopped=False
        )

    def held_router(self) -> None:
        """The router stopped from NetStudio: Start node brings it back."""
        Node.objects.filter(pk=self.router.pk).update(
            runtime_state=Node.RuntimeState.EXITED, user_stopped=True
        )

    def test_stop_node_cancels_the_services_run(self) -> None:
        services = self.held_services()
        self.running_router()
        stop = stop_node(self.lab, self.router, self.owner)
        self.assert_cancelled(services, "Cancelled by a stop of pe1.")
        self.assertEqual(stop.kind, Operation.Kind.NODE_STOP)

    def test_stop_of_several_nodes_cancels_the_services_run(self) -> None:
        services = self.held_services()
        self.running_router()
        stop_nodes(self.lab, [self.router], self.owner)
        self.assert_cancelled(services, "Cancelled by a stop of pe1.")

    def test_start_node_cancels_the_services_run(self) -> None:
        services = self.held_services()
        self.held_router()
        start = start_node(self.lab, self.router, self.owner)
        self.assert_cancelled(services, "Cancelled by a start of pe1.")
        self.assertEqual(start.kind, Operation.Kind.NODE_START)

    def test_start_of_several_nodes_cancels_the_services_run(self) -> None:
        services = self.held_services()
        self.held_router()
        start_nodes(self.lab, [self.router], self.owner)
        self.assert_cancelled(services, "Cancelled by a start of pe1.")

    def test_a_refused_stop_node_leaves_the_run(self) -> None:
        """A node that does not run refuses Stop node: the run goes on (one transaction)."""
        services = self.held_services()
        self.held_router()
        with self.assertRaisesMessage(Exception, "only a running node stops"):
            stop_node(self.lab, self.router, self.owner)
        services.refresh_from_db()
        self.assertEqual(services.status, Operation.Status.RUNNING)

    def test_a_provisioning_started_by_hand_refuses_stop_and_start_node(self) -> None:
        manual = provision(self.instance, self.owner)
        self.running_router()
        with self.assertRaisesMessage(LabBusy, "Provision tool is in progress"):
            stop_node(self.lab, self.router, self.owner)
        self.held_router()
        with self.assertRaisesMessage(LabBusy, "Provision tool is in progress"):
            start_node(self.lab, self.router, self.owner)
        manual.refresh_from_db()
        self.assertEqual(manual.status, Operation.Status.QUEUED)

    def test_other_actions_still_wait(self) -> None:
        """An extraction and the other actions are refused as before."""
        self.held_services()
        with self.assertRaisesMessage(LabBusy, "Enable management services is in progress"):
            extract_configs(self.lab, self.owner)
