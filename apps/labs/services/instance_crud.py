"""The CRUD of the stack instances of a lab, once, for the UI, the REST API and the MCP tools: what
the instance panel and the Packs tab do (provisioning, packs).

``InstanceCrud(user)`` reads with read access on the lab and changes with write access. An
instance is named by its name or its id. The refusals of the services (``ProvisionRefused``,
``PacksRefused``, ``LabActionRefused``) are a ``Conflict`` ``refused``; a pack that cannot be read
from its repository is a ``Conflict`` ``git_error``; ``PermissionDenied`` a ``Forbidden``.
"""

from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

from django.core.exceptions import PermissionDenied

from apps.catalog.models import Pack
from apps.catalog.services.pack_git import PackRefused, list_refs
from apps.core.errors import BadRequest, Conflict, Forbidden, NotFound
from apps.gitsync.services.errors import GitError
from apps.labs.models import Lab
from apps.labs.models.lab_stack import LabStack
from apps.labs.services import lab_packs
from apps.labs.services.access import Access, lab_for
from apps.operations.models import Operation
from apps.operations.services import provision as provisioning
from apps.operations.services.labs import LabActionRefused

#: The actions of ``InstanceCrud.pack_action``: the Packs tab, its version dialog, the studio
#: panel, the REST endpoints and the MCP tool ``lab_packs`` all go through it.
PACK_ACTIONS = (
    "add",
    "remove",
    "up",
    "down",
    "include",
    "exclude",
    "pin",
    "update",
    "refs",
    "apply",
)


class PackActionDone(NamedTuple):
    """What ``InstanceCrud.pack_action`` did: the message for the user and, for ``pin`` and
    ``update``, the label of the version the lab applies now."""

    message: str
    applies: str = ""


def refusals(call: Callable[[], Any]) -> Any:
    """Run ``call`` and turn the refusals of the instance services into ``DomainError``."""
    try:
        return call()
    except (
        provisioning.ProvisionRefused,
        lab_packs.PacksRefused,
        PackRefused,
        LabActionRefused,
    ) as error:
        raise Conflict(str(error), code="refused") from None
    except GitError as error:
        raise Conflict(str(error), code="git_error") from None
    except PermissionDenied as error:
        raise Forbidden(str(error) or "Not allowed.") from None


class InstanceCrud:
    """What ``user`` may read and do on the stack instances of labs."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def _instance(self, lab: Lab, ref) -> LabStack:
        """Return the instance of ``lab`` named or numbered ``ref`` (404 otherwise)."""
        text = str(ref).strip() if ref is not None else ""
        instances = lab.stacks.select_related("stack", "lab")
        found = None
        if text.isdigit():
            found = instances.filter(pk=int(text)).first()
        if found is None and text:
            found = instances.filter(name=text).first()
        if found is None:
            raise NotFound(f"No instance {text or '(none)'} in lab {lab.name}.")
        return found

    def pack(self, pack_id) -> Pack:
        """Return the pack ``pack_id`` (404 otherwise)."""
        try:
            pk = int(pack_id)
        except TypeError, ValueError:
            raise NotFound("Pick a pack of the Packs page.") from None
        pack = Pack.objects.filter(pk=pk).first()
        if pack is None:
            raise NotFound("Pick a pack of the Packs page.")
        return pack

    def list(self, lab_id) -> tuple[Lab, list[tuple[LabStack, dict | None]]]:
        """Return the lab and its instances with their panel (``None`` for a stack that runs
        nothing), read access. The panel holds no secret here."""
        lab = lab_for(self.user, lab_id)
        return lab, [
            (instance, provisioning.panel(instance, can_write=False))
            for instance in lab.stacks.select_related("stack", "lab").order_by("name")
        ]

    def get(self, lab_id, ref) -> tuple[LabStack, dict | None]:
        """Return one instance with its panel (read access)."""
        lab = lab_for(self.user, lab_id)
        instance = self._instance(lab, ref)
        return instance, provisioning.panel(instance, can_write=False)

    def provision(self, lab_id, ref) -> Operation:
        """Provision a tool now (the ``Provision`` button); 409 ``refused`` says why not."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        instance = self._instance(lab, ref)
        return refusals(lambda: provisioning.provision(instance, self.user))

    def reset(self, lab_id, ref) -> Operation | None:
        """Back to the start state of a tool: its members recreated, volumes empty, kept values
        forgotten. A stopped lab queues nothing (None): the next start does it."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        instance = self._instance(lab, ref)
        return refusals(lambda: provisioning.reset_instance(instance, self.user))

    def forget(self, lab_id, ref) -> list[str]:
        """Forget the values the steps kept (a token), without a reset: the next provisioning
        fetches them again. Returns their names; 409 ``refused`` while an operation runs."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        instance = self._instance(lab, ref)
        return refusals(lambda: provisioning.forget_kept(instance, self.user))

    def set_settings(self, lab_id, ref, data: Mapping) -> LabStack:
        """Keep the values given to the settings the stack declares (``values``: name to value);
        they apply at the next provisioning."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        instance = self._instance(lab, ref)
        values = data.get("values")
        if not isinstance(values, Mapping):
            raise BadRequest("values must map setting names to values.")
        refusals(
            lambda: provisioning.set_settings(instance, {k: str(v) for k, v in values.items()})
        )
        return instance

    # Packs of the lab (Packs tab): each instance receives the section of its stack.

    def lab_packs(self, lab_id) -> tuple[Lab, list[dict]]:
        """The packs of the lab in order, each with its version and the instances it reaches
        (read access)."""
        lab = lab_for(self.user, lab_id, Access.READ)
        return lab, lab_packs.version_rows(lab)

    def set_packs(self, lab_id, pack_ids: list) -> Lab:
        """Make the lab apply ``pack_ids`` in that order (a pack kept keeps its version)."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        if not isinstance(pack_ids, list) or not all(
            isinstance(pk, int) and not isinstance(pk, bool) for pk in pack_ids
        ):
            raise BadRequest("packs must be a list of pack ids.")
        refusals(lambda: lab_packs.set_packs(lab, pack_ids))
        return lab

    def add_pack(self, lab_id, pack_id) -> tuple[Lab, Pack]:
        """Append a pack to the packs of the lab."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        pack = self.pack(pack_id)
        refusals(lambda: lab_packs.add_pack(lab, pack))
        return lab, pack

    def remove_pack(self, lab_id, pack_id) -> tuple[Lab, Pack]:
        """Take a pack off the packs of the lab."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        pack = self.pack(pack_id)
        refusals(lambda: lab_packs.remove_pack(lab, pack))
        return lab, pack

    def apply_packs(self, lab_id) -> Operation:
        """Apply the packs: provision each instance a pack of the running lab reaches, one
        after the other; 409 ``refused`` says why not. Returns the first operation."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        return refusals(lambda: provisioning.apply_packs(lab, self.user))

    def set_receives(self, lab_id, pack_id, ref, receives: bool) -> tuple[Lab, Pack, LabStack]:
        """Make an instance receive a pack of the lab again, or leave it out."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        pack, instance = self.pack(pack_id), self._instance(lab, ref)
        refusals(lambda: lab_packs.set_receives(lab, pack, instance, receives))
        return lab, pack, instance

    def move_pack(self, lab_id, pack_id, delta: int) -> tuple[Lab, Pack]:
        """Move a pack of the lab ``delta`` places (-1: one place earlier)."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        pack = self.pack(pack_id)
        refusals(lambda: lab_packs.move_pack(lab, pack, delta))
        return lab, pack

    def pin_pack(self, lab_id, pack_id, ref_name: str = "", *, follow: bool = False) -> str:
        """Pin a pack of the lab at a version (``ref_name``: a branch, a tag or a commit; empty:
        the default branch), reading its repository now. ``follow`` reads again the branch it
        already follows. Returns the label of the version applied."""
        lab = lab_for(self.user, lab_id, Access.WRITE)
        pack = self.pack(pack_id)
        if follow:
            ref_name = (lab_packs.pinned(lab, pack) or {}).get("ref") or ""
        version = refusals(lambda: lab_packs.pin(lab, pack, ref_name))
        return lab_packs.label(pack, version, lab_packs.pinned(lab, pack))

    def pack_action(
        self, lab_id, action: str, pack_id=None, instance=None, ref: str = ""
    ) -> PackActionDone:
        """Run one action of ``PACK_ACTIONS`` on the packs of a lab: the one entry of the Packs
        tab, its version dialog, the studio panel, the REST endpoints and the MCP tool. Returns
        the message for the user (and the version applied for ``pin`` and ``update``).
        ``BadRequest`` for an unknown action, a missing pack or a missing instance."""
        if action == "apply":
            operation = self.apply_packs(lab_id)
            names = ", ".join(operation.options["apply"]["names"])
            return PackActionDone(f"Apply the packs: provisioning of {names}, one after the other")
        if action not in PACK_ACTIONS:
            raise BadRequest("Unknown action.")
        if pack_id is None:
            raise BadRequest("Send the id of a pack.")
        if action in ("pin", "update"):
            lab = lab_for(self.user, lab_id, Access.WRITE)
            shown = self.pin_pack(lab_id, pack_id, ref, follow=action == "update")
            return PackActionDone(f"{lab.name} applies {shown}", shown)
        if action == "refs":
            pack = self.pack(pack_id)
            refs = self.pack_refs(lab_id, pack_id)
            tags, branches = _count(refs["tags"], "tag"), _count(refs["branches"], "branch")
            return PackActionDone(f"{pack.source.name}: {tags}, {branches}")
        if action == "add":
            _, pack = self.add_pack(lab_id, pack_id)
            return PackActionDone(f"Pack {pack.name} added to the lab")
        if action == "remove":
            _, pack = self.remove_pack(lab_id, pack_id)
            return PackActionDone(f"Pack {pack.name} removed from the lab")
        if action in ("include", "exclude"):
            if not instance:
                raise BadRequest(f"{action} needs instance: the name or id of an instance.")
            _, pack, ref_instance = self.set_receives(
                lab_id, pack_id, instance, action == "include"
            )
            verb = "receives" if action == "include" else "is left out of"
            return PackActionDone(f"{ref_instance.name} {verb} {pack.name}")
        _, pack = self.move_pack(lab_id, pack_id, -1 if action == "up" else 1)
        return PackActionDone(
            f"Pack {pack.name} now runs {'earlier' if action == 'up' else 'later'}"
        )

    def pack_refs(self, lab_id, pack_id) -> dict:
        """Ask the repository of a pack for its branches and tags again (write access)."""
        lab_for(self.user, lab_id, Access.WRITE)
        pack = self.pack(pack_id)
        if pack.source is None:
            raise Conflict(f"{pack.name} has no Git source.", code="refused")
        return refusals(lambda: list_refs(pack.source))


def _count(items: list, word: str) -> str:
    """``1 tag``, ``2 branches``."""
    plural = "es" if word.endswith("ch") else "s"
    return f"{len(items)} {word}{'' if len(items) == 1 else plural}"
