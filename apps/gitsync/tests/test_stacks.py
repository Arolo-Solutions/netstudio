"""Git commit of a lab with a stack instance: the ``.clab.yml`` keeps the placeholders and never
holds a secret."""

from apps.gitsync.tests.helpers import git
from apps.gitsync.tests.test_operations import GitOperationCase
from apps.labs.models import LabStack
from apps.labs.services.topology import lab_payload, save_topology
from apps.labs.tests.test_stacks import make_stack, stack_nodes
from apps.labs.tests.topology_data import make_templates


class StackCommitTests(GitOperationCase):
    """The evpn-fabric lab of ``GitOperationCase`` with an instance ``tool1``."""

    def test_commit_keeps_placeholders(self) -> None:
        """The committed reference topology has ``${secret:...}``, not the secret."""
        make_templates()
        stack = make_stack()
        payload = lab_payload(self.lab)
        payload["nodes"] += stack_nodes(stack, "new-1", "tool1", start=500)
        payload["stacks"] = [{"id": "new-1", "stack": stack.slug, "name": "tool1"}]
        save_topology(self.lab, payload, self.user, payload["expected_version"])
        secret = LabStack.objects.get(lab=self.lab).get_secrets()["db_password"]
        self.nodes = {node.name: node for node in self.lab.nodes.all()}
        self.version("spine1", "hostname spine1\n")
        self.commit_all()
        text = self.remote_file("evpn-fabric.clab.yml")
        self.assertIn("${secret:db_password}", text)
        self.assertIn("${node:db}", text)
        everything = git("log", "-p", "--all", cwd=self.repo.bare)
        self.assertNotIn(secret, everything)
