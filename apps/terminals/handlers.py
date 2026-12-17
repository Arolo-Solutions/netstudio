"""What NetStudio does when a terminal job or operation ends.

The result of the ``terminal.session`` job ends its session with the reason the daemon gives
(``result.reason``, or the error of a failed job: the node refused the login...). An operation
that ends otherwise (its job expired) ends the session too.
"""

from django.conf import settings

from apps.operations.handlers import operation_handler, result_handler
from apps.operations.models import Job, Operation
from apps.terminals.models import TerminalSession
from apps.terminals.services.sessions import end_session


@result_handler(Job.Type.TERMINAL_SESSION)
def terminal_session_result(job: Job) -> None:
    """End the session of ``job`` with the reason of its result or its error."""
    session = TerminalSession.objects.filter(operation_id=job.operation_id).first()
    if session is None:
        return
    result = job.result if isinstance(job.result, dict) else {}
    packets = result.get("packets")
    if session.is_capture and isinstance(packets, int) and not isinstance(packets, bool):
        # What tcpdump counted, before the end writes the audit.
        TerminalSession.objects.filter(pk=session.pk).update(packets=max(0, packets))
        session.packets = max(0, packets)
    if session.is_capture and (result.get("pcap_error") or job.status != Job.Status.SUCCEEDED):
        # Why no pcap comes: the browser stops waiting for it and says so.
        reason = str(result.get("pcap_error") or "the capture did not start")[:300]
        TerminalSession.objects.filter(pk=session.pk).update(pcap_error=reason)
        if job.operation_id:
            job.operation.append_log([f"No pcap: {reason}."])
    if session.is_capture and result.get("pcap_truncated") is True and job.operation_id:
        job.operation.append_log(
            [
                f"The pcap was cut at the last whole packet within {settings.CAPTURE_MAX_MB} MB "
                f"(tcpdump wrote {result.get('pcap_total_bytes', '?')} B)."
            ]
        )
    if job.status == Job.Status.SUCCEEDED:
        reason = str(result.get("reason") or "ended")
        end_session(session, reason, from_job=True)
    else:
        end_session(
            session,
            job.error or "the daemon could not open the terminal",
            failed=True,
            from_job=True,
        )


@operation_handler(Operation.Kind.TERMINAL)
def terminal_operation_ended(operation: Operation) -> None:
    """End the session of a terminal operation that ended without its job result."""
    session = TerminalSession.objects.filter(operation=operation).first()
    if session is not None and session.is_live:
        end_session(session, operation.summary or "ended", from_job=True)
