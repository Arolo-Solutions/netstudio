"""Bodies of the terminal relay calls of the daemon
(``tests/contract/terminals.json``).

Read in the daemon API views; ``BadPayload`` becomes a 400.
"""

import base64
import binascii
from typing import Any

from apps.daemonapi.payloads import BadPayload
from apps.terminals.services.relay import DAEMON_MAX_WAIT, MAX_OUTPUT_CHUNK, OutputItem, PollItem

#: Most sessions in one call (more than a host runs: ``TERMINAL_PER_HOST``).
MAX_SESSIONS = 200


def _int(item: dict[str, Any], key: str, *, low: int = 0, high: int = 2**31 - 1) -> int:
    """Read the integer ``key`` of ``item`` (0 when absent), within ``low`` and ``high``."""
    value = item.get(key, 0)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise BadPayload(f"'{key}' must be an integer from {low} to {high}.")
    return value


def _sessions(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the ``sessions`` list of ``data``: objects with a positive ``id``."""
    sessions = data.get("sessions", [])
    if not isinstance(sessions, list) or len(sessions) > MAX_SESSIONS:
        raise BadPayload(f"'sessions' must be a list of at most {MAX_SESSIONS} objects.")
    if not all(isinstance(item, dict) for item in sessions):
        raise BadPayload("Each session must be an object.")
    for item in sessions:
        _int(item, "id", low=1)
    return sessions


def read_poll(data: dict[str, Any]) -> tuple[int, list[PollItem]]:
    """Read ``POST /terminals/poll``: ``wait`` and the sessions the daemon runs."""
    wait = _int(data, "wait", high=DAEMON_MAX_WAIT)
    items = [
        PollItem(
            id=item["id"],
            input_seq=_int(item, "input_seq"),
            cols=_int(item, "cols", high=1000),
            rows=_int(item, "rows", high=1000),
        )
        for item in _sessions(data)
    ]
    return wait, items


def read_output(data: dict[str, Any]) -> list[OutputItem]:
    """Read ``POST /terminals/output``: the output chunk and the state of each session."""
    items = []
    for item in _sessions(data):
        raw = item.get("data", "")
        if not isinstance(raw, str):
            raise BadPayload("'data' must be base64 text.")
        try:
            chunk = base64.b64decode(raw, validate=True)
        except binascii.Error, ValueError:
            raise BadPayload("'data' must be base64 text.") from None
        if len(chunk) > MAX_OUTPUT_CHUNK:
            raise BadPayload(f"'data' must hold at most {MAX_OUTPUT_CHUNK} bytes.")
        state, host_key = item.get("state", ""), item.get("host_key", "")
        if state not in ("", "open") or not isinstance(host_key, str) or len(host_key) > 100:
            raise BadPayload("'state' must be 'open' and 'host_key' a fingerprint.")
        changed = item.get("host_key_changed", False)
        if not isinstance(changed, bool):
            raise BadPayload("'host_key_changed' must be true or false.")
        seq = _int(item, "seq")
        if chunk and seq == 0:
            raise BadPayload("Output needs its 'seq'.")
        items.append(
            OutputItem(
                id=item["id"],
                seq=seq,
                data=chunk,
                state=state,
                host_key=host_key,
                host_key_changed=changed,
            )
        )
    return items
