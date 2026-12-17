"""A file of a node, bound read-only (by default) at a path of its container.

NetStudio stores the content; a start writes it in the lab folder on the host
(``files/<node>/<name>``) and the generated ``.clab.yml`` binds it into the container
(``binds: [files/<node>/<name>:<path>:ro]``). The host side is always a file NetStudio wrote:
users never give a host path.
"""

from django.db import models

#: Largest content of a node file (text, or a small binary file).
MAX_NODE_FILE_BYTES = 1024 * 1024
#: Most files of one node.
MAX_NODE_FILES = 20


class NodeFile(models.Model):
    """A file NetStudio writes in the lab folder and binds into a node."""

    node = models.ForeignKey("labs.Node", on_delete=models.CASCADE, related_name="files")
    name = models.CharField(
        max_length=100,
        help_text="File name in the lab folder (letters, digits, '.', '_', '-'), unique per node.",
    )
    path = models.CharField(
        max_length=255, help_text="Absolute path of the file in the container, unique per node."
    )
    content = models.BinaryField(help_text="Content, at most 1 MB.")
    read_only = models.BooleanField(default=True, help_text="Bound read-only (:ro).")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "lab_node_files"
        verbose_name = "node file"
        verbose_name_plural = "node files"
        ordering = ["node", "name"]
        constraints = [
            models.UniqueConstraint(fields=["node", "name"], name="labs_nodefile_name_unique"),
            models.UniqueConstraint(fields=["node", "path"], name="labs_nodefile_path_unique"),
        ]

    def __str__(self) -> str:
        """Return ``node:name``."""
        return f"{self.node_id}:{self.name}"

    @property
    def lab_path(self) -> str:
        """Path of the file in the lab folder, relative to the topology file."""
        return node_file_path(self.node.name, self.name)


def node_file_path(node_name: str, name: str) -> str:
    """Return ``files/<node>/<name>``, where a start writes the file of a node."""
    return f"files/{node_name}/{name}"
