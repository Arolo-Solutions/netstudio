"""``TopologyCrud``: the topology for the studio, the REST API and the MCP tools."""

from django.test import TestCase

from apps.core.errors import BadRequest, Conflict, Forbidden, NotFound
from apps.hosts.models import Host
from apps.labs.models import Lab, LabShare
from apps.labs.services.topology_crud import TopologyCrud
from apps.labs.tests.helpers import make_host, make_lab, make_user
from apps.labs.tests.topology_data import make_templates, node


class TopologyCrudTests(TestCase):
    """Access, and the refusals of the topology services as ``DomainError``."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An owner, a reader and an empty draft lab."""
        cls.owner = make_user("owner")
        cls.reader = make_user("reader")
        cls.stranger = make_user("stranger")
        cls.lab = make_lab(cls.owner, make_host(status=Host.Status.ONLINE))
        LabShare.objects.create(lab=cls.lab, user=cls.reader, access=LabShare.Access.READ)

    def test_read_and_write_access(self) -> None:
        """A read share reads the topology and cannot save it; a stranger gets a 404."""
        payload = TopologyCrud(self.reader).get(self.lab.pk)
        self.assertEqual(payload["nodes"], [])
        with self.assertRaises(Forbidden):
            TopologyCrud(self.reader).save(self.lab.pk, payload)
        with self.assertRaises(NotFound):
            TopologyCrud(self.stranger).get(self.lab.pk)

    def test_save_round_trip_and_stale_version(self) -> None:
        """The stored payload saves back; the same version twice is a ``conflict``."""
        crud = TopologyCrud(self.owner)
        payload = crud.get(self.lab.pk)
        saved = crud.save(self.lab.pk, payload)
        self.assertGreater(saved["topology_version"], payload["expected_version"])
        with self.assertRaises(Conflict) as stale:
            crud.save(self.lab.pk, payload)
        self.assertEqual(stale.exception.code, "conflict")
        self.assertEqual(stale.exception.details["topology_version"], saved["topology_version"])

    def test_bad_payload(self) -> None:
        """A payload that is not an object is a 400 ``bad_payload``."""
        with self.assertRaises(BadRequest) as bad:
            TopologyCrud(self.owner).save(self.lab.pk, [])
        self.assertEqual(bad.exception.code, "bad_payload")

    def test_validate_stored_and_payload(self) -> None:
        """Without a payload the stored topology is validated, with read access."""
        stored = TopologyCrud(self.reader).validate(self.lab.pk)
        self.assertTrue(stored["ok"])
        payload = TopologyCrud(self.owner).get(self.lab.pk)
        self.assertEqual(TopologyCrud(self.owner).validate(self.lab.pk, payload)["errors"], [])
        with self.assertRaises(Forbidden):
            TopologyCrud(self.reader).validate(self.lab.pk, payload)

    def test_deployed_lab_is_read_only(self) -> None:
        """Adding a node to a deployed lab is a 409 ``read_only``."""
        make_templates()
        crud = TopologyCrud(self.owner)
        self.lab.transition_to(Lab.State.DEPLOYING, reason="test")
        self.lab.transition_to(Lab.State.RUNNING, reason="test")
        payload = crud.get(self.lab.pk)
        payload["nodes"].append(node("new-1", "r1"))
        with self.assertRaises(Conflict) as refused:
            crud.save(self.lab.pk, payload)
        self.assertEqual(refused.exception.code, "read_only")
