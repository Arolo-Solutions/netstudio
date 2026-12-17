"""A link between two interfaces of two nodes of a lab."""

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q


class Link(models.Model):
    """A cable from ``a_node:a_interface`` to ``b_node:b_interface``.

    "An interface carries one link" across both sides is checked by
    ``labs.services.topology.validate()``: a constraint cannot see both columns.
    """

    lab = models.ForeignKey("labs.Lab", on_delete=models.CASCADE, related_name="links")
    a_node = models.ForeignKey("labs.Node", on_delete=models.CASCADE, related_name="links_a")
    a_interface = models.CharField(max_length=50)
    b_node = models.ForeignKey("labs.Node", on_delete=models.CASCADE, related_name="links_b")
    b_interface = models.CharField(max_length=50)
    label = models.CharField(max_length=100, blank=True)
    mtu = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(576), MaxValueValidator(65535)],
        help_text="Empty: the containerlab default.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "lab_links"
        verbose_name = "link"
        verbose_name_plural = "links"
        ordering = ["lab", "id"]
        constraints = [
            models.CheckConstraint(condition=~Q(a_node=F("b_node")), name="labs_link_not_self"),
            models.UniqueConstraint(
                fields=["lab", "a_node", "a_interface"], name="labs_link_a_interface_unique"
            ),
            models.UniqueConstraint(
                fields=["lab", "b_node", "b_interface"], name="labs_link_b_interface_unique"
            ),
        ]

    def __str__(self) -> str:
        """Return ``a:eth1 -- b:eth1``."""
        return f"{self.a_node.name}:{self.a_interface} -- {self.b_node.name}:{self.b_interface}"
