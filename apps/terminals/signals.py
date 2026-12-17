"""Receivers of the terminals app.

A session deleted with its lab or node (cascade) never reaches ``end_session``: its operation
would stay "running" in the activity and its job would keep the sealed password. The receiver
ends the operation and removes the password.
"""

from django.db.models.signals import post_delete
from django.dispatch import receiver

from apps.operations.models import Operation
from apps.operations.services.terminals import end_terminal, forget_password
from apps.terminals.models import TerminalSession
from apps.terminals.services.captures import delete_pcap_file


@receiver(post_delete, sender=TerminalSession, dispatch_uid="terminals_session_deleted")
def session_deleted(sender, instance: TerminalSession, **kwargs) -> None:
    """End the operation of a deleted session, remove the password from its job and the pcap
    of a capture from the storage."""
    if instance.pcap:
        # After the commit: a rolled back delete keeps its row, and so its file.
        delete_pcap_file(instance.pcap.name)
    operation = Operation.objects.filter(pk=instance.operation_id).first()
    if operation is None:
        return
    if instance.is_live:
        end_terminal(operation, "ended: the node or the lab was deleted")
    forget_password(operation)
