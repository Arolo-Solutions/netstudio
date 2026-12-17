"""The CRUD of the shares of a lab, once, for the UI, the REST API and the MCP tools.

``ShareCrud(user)`` reads the shares with read access on the lab and changes them with admin
access (the owner, administrators, admin shares). Like ``LabCrud``, its data is a
plain dict and its refusals are ``DomainError``: ``Invalid`` carries the bound form.
"""

from collections.abc import Mapping

from django.db import transaction

from apps.core.args import list_arg, text_arg
from apps.core.errors import BadRequest, Invalid, NotFound, form_errors, invalid_form
from apps.labs.forms import ShareAccessForm, ShareAddForm, ShareModeForm
from apps.labs.forms.share import EVERYONE, SELECTED
from apps.labs.models import Lab, LabShare
from apps.labs.services.access import Access, lab_for
from apps.labs.services.labs import (
    ShareRefused,
    add_share,
    remove_share,
    set_everyone_access,
    set_share_access,
    share_name,
    share_rows,
)

LEVELS = LabShare.Access.values


class ShareCrud:
    """What ``user`` may do on the shares of labs."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def list(self, lab_id) -> tuple[Lab, list[LabShare]]:
        """Return the lab (``everyone_access`` is on it) and its shares (read access)."""
        lab = lab_for(self.user, lab_id)
        return lab, list(share_rows(lab))

    def _share(self, lab: Lab, share_id) -> LabShare:
        """Return the share ``share_id`` of ``lab`` (404 otherwise)."""
        share = lab.shares.select_related("user", "team").filter(pk=_pk(share_id)).first()
        if share is None:
            raise NotFound("No share matches the given id.")
        return share

    def set_mode(self, lab_id, data: Mapping) -> str:
        """Open the lab to Everyone at one level, or to the selected users and teams only.

        ``everyone_access`` (``read``/``write``/``admin``, or empty); ``mode`` (``everyone`` or
        ``selected``) is the dialog's own choice, and follows ``everyone_access`` when left out.
        Returns the Everyone access now set (``""`` for selected users and teams). The user and
        team shares stay.
        """
        lab = lab_for(self.user, lab_id, Access.ADMIN)
        everyone = text_arg(data, "everyone_access")
        form = ShareModeForm(
            {
                "mode": text_arg(data, "mode") or (EVERYONE if everyone else SELECTED),
                "everyone_access": everyone,
            }
        )
        if not form.is_valid():
            raise invalid_form(form, "Pick Everyone or Selected users and teams.")
        access = form.cleaned_data["everyone_access"]
        set_everyone_access(lab, access)
        return access

    def add(self, lab_id, data: Mapping) -> LabShare:
        """Share the lab with a user or a team (``target``: ``user:<id>`` or ``team:<id>``)."""
        lab = lab_for(self.user, lab_id, Access.ADMIN)
        form = ShareAddForm(
            {"target": text_arg(data, "target"), "access": text_arg(data, "access")}
        )
        if not form.is_valid():
            raise Invalid(
                "Pick a user or a team.", details={"fields": form_errors(form)}, form=form
            )
        try:
            return add_share(lab, form.cleaned_data["target"], form.cleaned_data["access"])
        except ShareRefused as error:
            form.add_error("target", str(error))
            raise Invalid(
                str(error), details={"fields": {"target": [str(error)]}}, form=form
            ) from None

    def set_access(self, lab_id, share_id, data: Mapping) -> LabShare:
        """Change the access given by a share."""
        lab = lab_for(self.user, lab_id, Access.ADMIN)
        share = self._share(lab, share_id)
        form = ShareAccessForm({"access": text_arg(data, "access")})
        if not form.is_valid():
            raise invalid_form(form, "Pick read-only, read-write or admin.")
        set_share_access(share, form.cleaned_data["access"])
        return share

    def remove(self, lab_id, share_id) -> str:
        """Remove a share; return the name of its user or team."""
        lab = lab_for(self.user, lab_id, Access.ADMIN)
        share = self._share(lab, share_id)
        name = share_name(share)
        remove_share(share)
        return name

    def replace(self, lab_id, data: Mapping) -> Lab:
        """Replace the shares of a lab: ``everyone_access`` (null for selected users and teams
        only) and ``shares`` (``[{target: "user:<id>"|"team:<id>", access}]``). Shares not
        listed are removed; the change is all or nothing."""
        lab = lab_for(self.user, lab_id, Access.ADMIN)
        everyone = text_arg(data, "everyone_access")
        if everyone and everyone not in LEVELS:
            raise BadRequest(f"everyone_access must be null or one of {', '.join(LEVELS)}.")
        wanted: dict[str, str] = {}
        for item in list_arg(data, "shares") or []:
            if not isinstance(item, dict):
                raise BadRequest("shares must be a list of {target, access} objects.")
            target, access = item.get("target"), item.get("access") or LabShare.Access.READ
            if not isinstance(target, str) or access not in LEVELS:
                raise BadRequest(
                    "Each share needs a target (user:<id> or team:<id>) and an access."
                )
            wanted[target] = access
        try:
            with transaction.atomic():
                current = {_target(share): share for share in lab.shares.all()}
                for target, share in current.items():
                    if target not in wanted:
                        remove_share(share)
                    elif wanted[target] != share.access:
                        set_share_access(share, wanted[target])
                for target, access in wanted.items():
                    if target not in current:
                        add_share(lab, target, access)
                if everyone != (lab.everyone_access or ""):
                    set_everyone_access(lab, everyone)
        except ShareRefused as error:
            raise Invalid(str(error), details={"fields": {"shares": [str(error)]}}) from None
        return lab


def _pk(value) -> int:
    """Return ``value`` as an id (404 for one that is not a number)."""
    try:
        return int(value)
    except TypeError, ValueError:
        raise NotFound("No share matches the given id.") from None


def _target(share: LabShare) -> str:
    """Return the ``user:<id>`` or ``team:<id>`` of a share."""
    return f"team:{share.team_id}" if share.team_id else f"user:{share.user_id}"
