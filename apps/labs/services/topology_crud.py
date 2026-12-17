"""The CRUD of the topology of a lab, once, for the studio, the REST API and the MCP tools: read it,
save it, validate it, preview its ``.clab.yml``.

``TopologyCrud(user)`` reads with read access on the lab and writes with write access. It maps
the refusals of ``labs.services.topology`` to ``DomainError`` once:

- ``PayloadError`` is a ``BadRequest`` (code ``bad_payload``);
- ``TopologyConflict``, someone saved since ``expected_version``, a ``Conflict`` ``conflict``
  with the current ``topology_version`` in its details;
- ``TopologyReadOnly``, a deployed lab changed beyond its forwards, a ``Conflict`` ``read_only``;
- ``TopologyInvalid``, a blocking validation error, an ``Invalid`` whose details are the issues.

Nothing is written on an error.

The studio, the REST API and the MCP tools save stack instances under the same rules: the save
checks them (``topology.stacks``: member names, no member renamed, deleted or linked alone),
creates a new instance with the snapshot and the secrets of its stack, and never returns a
secret (``lab_payload`` has none).
"""

from collections.abc import Callable, Mapping
from typing import Any

from apps.core.errors import BadRequest, Conflict, Invalid
from apps.labs.services.access import Access, lab_for, satisfies
from apps.labs.services.clab import preview_clab_yaml
from apps.labs.services.topology import (
    PayloadError,
    TopologyConflict,
    TopologyInvalid,
    TopologyReadOnly,
    lab_payload,
    parse_payload,
    save_topology,
    validate,
)
from apps.labs.services.topology.summary import can_start, summary


def refusals(call: Callable[[], Any]) -> Any:
    """Run ``call`` and turn the refusals of the topology services into ``DomainError``."""
    try:
        return call()
    except PayloadError as error:
        raise BadRequest(str(error), code="bad_payload") from None
    except TopologyConflict as error:
        raise Conflict(
            str(error), code="conflict", details={"topology_version": error.current}
        ) from None
    except TopologyReadOnly as error:
        raise Conflict(str(error), code="read_only") from None
    except TopologyInvalid as error:
        raise Invalid(str(error), details=error.result.as_dict()) from None


class TopologyCrud:
    """What ``user`` may read and change on the topology of labs."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def get(self, lab_id) -> dict:
        """Return the stored topology in the studio payload format (read access)."""
        return lab_payload(lab_for(self.user, lab_id))

    def save(
        self,
        lab_id,
        payload: Mapping | dict,
        *,
        images: bool = False,
    ) -> dict:
        """Save a studio payload at its ``expected_version`` (write access).

        Returns ``{topology_version, ids, topology, errors, warnings, summary}``: ``ids`` maps
        each client id to its new row id, ``topology`` is the stored topology after the save
        (host ports allocated, pending states), ``summary`` that of the stored topology
        (``topology.summary``). ``images``: the summary carries ``image_choices`` (the studio
        only). Stack instances are added, renamed and removed as in the studio.
        """
        lab = lab_for(self.user, lab_id, Access.WRITE)

        def write() -> dict:
            """Parse and save."""
            topology = parse_payload(payload)
            result = save_topology(
                lab,
                topology,
                self.user,
                topology.expected_version,
            )
            stored = lab_payload(lab)
            return {
                "topology_version": result.topology_version,
                "ids": result.ids,
                "topology": stored,
                **result.validation.as_dict(),
                "summary": summary(
                    lab,
                    parse_payload(stored),
                    result.validation,
                    startable=can_start(lab, True),
                    images=images,
                ),
            }

        return refusals(write)

    def save_stored(self, lab_id, payload: dict, expected_version: int | None = None) -> dict:
        """Save ``payload``, a change of the stored topology, at ``expected_version`` (the
        version it was loaded at, when None): an edit made meanwhile is a ``conflict``.

        Returns ``{topology_version, ids, errors, warnings}``.
        """
        lab = lab_for(self.user, lab_id, Access.WRITE)
        version = payload["expected_version"] if expected_version is None else expected_version

        def write() -> dict:
            """Save the payload."""
            result = save_topology(lab, payload, self.user, version)
            return {
                "topology_version": result.topology_version,
                "ids": result.ids,
                **result.validation.as_dict(),
            }

        return refusals(write)

    def validate(self, lab_id, payload: Mapping | None = None, *, images: bool = False) -> dict:
        """Validate the stored topology (read access) or ``payload`` (write access, as the studio
        asks it), writing nothing: ``{ok, topology_version, errors, warnings, summary}``.

        ``summary`` (``topology.summary``): counts, start verdict, memory estimate, pending
        forwards; ``images``: plus ``image_choices`` (the studio only).
        """
        if payload is None:
            lab = lab_for(self.user, lab_id)
            topology = parse_payload(lab_payload(lab))
        else:
            lab = lab_for(self.user, lab_id, Access.WRITE)
            topology = refusals(lambda: parse_payload(payload))
        result = refusals(lambda: validate(lab, topology, self.user))
        startable = can_start(lab, satisfies(lab.api_access, Access.WRITE))
        return {
            "ok": result.ok,
            "topology_version": lab.topology_version,
            **result.as_dict(),
            "summary": summary(lab, topology, result, startable=startable, images=images),
        }

    def preview_clab(self, lab_id, payload: Mapping) -> str:
        """Return the ``.clab.yml`` a save of ``payload`` would deploy, writing nothing."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        return refusals(lambda: preview_clab_yaml(lab, parse_payload(payload), self.user))
