"""The CRUD of the lab hosts, once, for the UI, the REST API and the MCP tools: what a
new lab can use (list, get) and what administrators do on a host (register, settings, enrollment
token, revoke, delete, maintenance, free disk space).

``HostCrud(user)``: a role that creates labs reads the hosts (``HostChoice``: the host, its lab
count, whether it takes a new lab); administrators change them.

The settings are checked by ``HostForm``, the form of the Add host dialog and of the Settings
tab, whatever the caller: the page posts it, the API turns its JSON into the same post
(``form_values``), so a value is refused the same way everywhere.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from django.db.models import ProtectedError, QuerySet

from apps.catalog.models import Image
from apps.core import events
from apps.core.errors import BadRequest, Conflict, Forbidden, NotFound, invalid_form
from apps.hosts.forms import HostExternalNetworkForm, HostForm
from apps.hosts.models import EnrollmentToken, Host, HostCheck, HostExternalNetwork, OrphanVolume
from apps.hosts.services import (
    HostInUse,
    can_add_host,
    create_host,
    delete_host,
    host_limit_error,
    issue_enrollment_token,
    revoke_daemon,
    set_maintenance,
    update_host,
)
from apps.hosts.services.images import SHOW_CHOICES, HostImageRow, host_image_rows
from apps.hosts.services.tokens import active_enrollment_token
from apps.labs.services.access import is_administrator, require_creator
from apps.labs.services.labs import HostChoice, host_choices
from apps.operations.models import Operation
from apps.operations.services import (
    ImageTransferRefused,
    VolumeActionRefused,
    remove_image,
    remove_orphan_volume,
    send_image,
)
from apps.operations.services.operations import request_host_facts
from apps.operations.services.prune import CHOICE_KEYS, PruneRefused, prune_host

#: The values a new host starts with, as the Add host form shows them.
NEW_HOST_DEFAULTS = {"port_range": "20000-29999", "mgmt_pool": "172.20.0.0/16"}
#: The settings of a host: the fields of ``HostForm``.
SETTING_FIELDS = (
    "name",
    "description",
    "address",
    "public_address",
    "port_range",
    "mgmt_pool",
    "note",
)


def host_settings(host: Host) -> dict[str, str]:
    """Return the settings of ``host`` as ``HostForm`` posts them."""
    return {
        "name": host.name,
        "description": host.description,
        "address": host.address,
        "public_address": host.public_address,
        "port_range": host.port_range,
        "mgmt_pool": host.mgmt_pool,
        "note": host.note,
    }


def form_values(data: Mapping) -> dict[str, str]:
    """Return the settings of ``data`` as form values: a string as is, null as empty. Keys
    that are not settings are left out."""
    values = {}
    for key in SETTING_FIELDS:
        if key not in data:
            continue
        value = data.get(key)
        if value is None:
            values[key] = ""
        elif isinstance(value, str):
            values[key] = value
        else:
            raise BadRequest(f"{key} must be a string.")
    return values


#: The fields of an external network, as its dialog posts them.
NETWORK_FIELDS = ("docker_network", "subnet", "gateway", "description")
#: The status filter of the Checks tab: ``?status=`` and the ``ok`` of the checks it keeps.
CHECK_FILTERS = {"": None, "ok": True, "error": False}


def _strings(data: Mapping, fields: tuple[str, ...]) -> dict[str, str]:
    """Return the ``fields`` of ``data`` as form values (null: empty); others are left out."""
    values = {}
    for key in fields:
        if key not in data:
            continue
        value = data.get(key)
        if value is not None and not isinstance(value, str):
            raise BadRequest(f"{key} must be a string.")
        values[key] = value or ""
    return values


@dataclass(frozen=True)
class Enrollment:
    """A fresh enrollment token of a host: the token in clear (shown once) and its row."""

    host: Host
    token: str
    row: EnrollmentToken


class HostCrud:
    """What ``user`` may read and do on hosts."""

    def __init__(self, user) -> None:
        """Act as ``user``."""
        self.user = user

    def _admin(self) -> None:
        """Refuse anyone but an administrator (403 ``admin_only``)."""
        if not is_administrator(self.user):
            raise Forbidden("Only administrators can do this.", code="admin_only")

    def list(self) -> list[HostChoice]:
        """Return the hosts, by name (a role that creates labs)."""
        require_creator(self.user)
        return host_choices(self.user)

    def get(self, host_id) -> HostChoice:
        """Return one host (404 for an unknown id), for a role that creates labs."""
        require_creator(self.user)
        return self._choice(host_id)

    @staticmethod
    def _host(host_id) -> Host:
        """Return host ``host_id`` (404 for an unknown id)."""
        try:
            pk = int(host_id)
        except TypeError, ValueError:
            raise NotFound("No host matches the given id.") from None
        host = Host.objects.filter(pk=pk).first()
        if host is None:
            raise NotFound("No host matches the given id.")
        return host

    def host(self, host_id) -> Host:
        """Return host ``host_id`` for an administrator (404 for an unknown id)."""
        self._admin()
        return self._host(host_id)

    def new_form(self) -> HostForm:
        """Return the empty Add host form, with the defaults of a new host. ``Conflict``
        (``edition_limit``) when the edition allows no more hosts."""
        self._admin()
        if not can_add_host():
            raise host_limit_error()
        return HostForm(initial=NEW_HOST_DEFAULTS)

    def create(self, data: Mapping) -> Enrollment:
        """Register a host (``pending``) with its first enrollment token (administrators).

        ``data`` holds the settings (``SETTING_FIELDS``); ``port_range`` and ``mgmt_pool`` left
        out take the defaults of the Add host form. Returns the host and the token in clear,
        to show once in the install command. ``Invalid`` carries the bound form; ``Conflict``
        (``edition_limit``) when the edition allows no more hosts.
        """
        self._admin()
        form = HostForm({**NEW_HOST_DEFAULTS, **form_values(data)})
        if not form.is_valid():
            raise invalid_form(form, "The host was not saved.")
        host = form.save(commit=False)
        token = create_host(host)
        return Enrollment(host, token, active_enrollment_token(host))

    def update(self, host_id, data: Mapping) -> Host:
        """Change the settings of a host (administrators): a setting left out of ``data`` keeps
        its value. The Settings tab rules apply (the port range and the pool keep what the labs
        use, the maximum stays above the deployed labs). ``Invalid`` carries the bound form."""
        self._admin()
        host = self._host(host_id)
        form = HostForm({**host_settings(host), **form_values(data)}, instance=host)
        if not form.is_valid():
            raise invalid_form(form, "The host settings were not saved.")
        update_host(form.save(commit=False))
        return host

    def delete(self, host_id) -> str:
        """Delete a host with its tokens, credential and checks (administrators); return its
        name. A host with labs is a 409 ``in_use``: a lab never changes host."""
        self._admin()
        host = self._host(host_id)
        name = host.name
        try:
            delete_host(host)
        except HostInUse as error:
            raise Conflict(str(error), code="in_use") from None
        return name

    def issue_token(self, host_id) -> Enrollment:
        """Issue a new enrollment token for a host (administrators); the previous one stops
        working. On a registered host it reinstalls the daemon: the new daemon enrolls the same
        host. Returns the token in clear, to show once."""
        self._admin()
        host = self._host(host_id)
        token, row = issue_enrollment_token(host)
        return Enrollment(host, token, row)

    def revoke(self, host_id) -> Host:
        """Revoke the daemon of a host (administrators): its credential and its unused token
        stop working at once, a new installation is needed. 409 ``refused`` when no daemon
        credential is active, as the page offers no Revoke then."""
        self._admin()
        host = self._host(host_id)
        if host.active_credential is None:
            raise Conflict("No daemon credential is active on this host.", code="refused")
        revoke_daemon(host)
        return host

    def _choice(self, host_id) -> HostChoice:
        """Return the ``HostChoice`` of host ``host_id`` (404 otherwise)."""
        try:
            pk = int(host_id)
        except TypeError, ValueError:
            raise NotFound("No host matches the given id.") from None
        choice = next((item for item in host_choices(self.user) if item.host.pk == pk), None)
        if choice is None:
            raise NotFound("No host matches the given id.")
        return choice

    def set_maintenance(self, host_id, on: bool) -> Host:
        """Put a host in maintenance (``on``) or end it (administrators): the state asked for,
        never a flip, so a second request changes nothing."""
        self._admin()
        host = self._choice(host_id).host
        set_maintenance(host, bool(on))
        return host

    def refresh(self, host_id) -> Operation:
        """Ask the daemon of a host for a fresh report (administrators), as the Refresh button.
        Returns the operation; a check still waiting is reused, and an offline daemon gets the
        job when it reconnects."""
        self._admin()
        host = self._choice(host_id).host
        return request_host_facts(host, self.user)

    def prune(self, host_id, types) -> Operation:
        """Free disk space on a host (administrators): ``types`` among ``CHOICE_KEYS``. Returns
        the operation; a host that cannot be pruned now is a 409 ``refused``."""
        self._admin()
        host = self._choice(host_id).host
        if not isinstance(types, (list, set, tuple)) or not all(isinstance(t, str) for t in types):
            raise BadRequest(f"types must be a list among {', '.join(CHOICE_KEYS)}.")
        unknown = sorted(set(types) - set(CHOICE_KEYS))
        if unknown:
            raise BadRequest(f"Unknown types: {', '.join(unknown)}.")
        try:
            return prune_host(host, self.user, set(types))
        except PruneRefused as error:
            raise Conflict(str(error), code="refused") from None

    # External management networks (the Settings tab).

    def network(self, host_id, network_id) -> HostExternalNetwork:
        """Return the external network ``network_id`` of a host (administrators, 404)."""
        host = self.host(host_id)
        try:
            pk = int(network_id)
        except TypeError, ValueError:
            raise NotFound("No external network matches the given id.") from None
        network = HostExternalNetwork.objects.filter(pk=pk, host=host).first()
        if network is None:
            raise NotFound("No external network matches the given id.")
        return network

    def save_network(self, host_id, data: Mapping, network_id=None) -> HostExternalNetwork:
        """Declare an external network of a host, or change one (``network_id``), with the
        checks of its dialog (administrators). A field left out keeps its value. While labs use
        the network, its name and subnet cannot change: a new value is refused, not ignored.
        ``Invalid`` carries the bound form."""
        host = self.host(host_id)
        network = self.network(host.pk, network_id) if network_id is not None else None
        current = {}
        if network is not None:
            current = {name: getattr(network, name) or "" for name in NETWORK_FIELDS}
        values = _strings(data, NETWORK_FIELDS)
        form = HostExternalNetworkForm({**current, **values}, instance=network, host=host)
        valid = form.is_valid()
        if form.in_use:
            for name in ("docker_network", "subnet"):
                if name in values and values[name].strip() != current[name]:
                    form.add_error(name, "Labs use this network: it cannot change.")
                    valid = False
        if not valid:
            raise invalid_form(form, "The external network was not saved.")
        added = network is None
        changes = events.saved_changes(form.instance)
        saved = form.save()
        if added or changes:
            name = f"External network {saved.docker_network}"
            events.record(
                "host.changed",
                f"Host {host.name}",
                changes=[(name, "", "added" if added else "changed"), *changes],
            )
        return saved

    def remove_network(self, host_id, network_id) -> str:
        """Remove the declaration of an external network (administrators); the Docker network
        on the host is not touched. 409 ``in_use`` while labs use it. Returns its name."""
        network = self.network(host_id, network_id)
        name = network.docker_network
        host = network.host if events.enabled() else None
        labs = list(network.labs.order_by("name").values_list("name", flat=True))
        try:
            network.delete()
        except ProtectedError:
            raise Conflict(
                f"{name} is used by labs: {', '.join(labs)}. It was not removed.", code="in_use"
            ) from None
        if host is not None:
            change = (f"External network {name}", "", "removed")
            events.record("host.changed", f"Host {host.name}", changes=[change])
        return name

    # Images (the Images tab).

    def images(self, host_id, search: str = "", show: str = "") -> list[HostImageRow]:
        """Return the images of the library compared with a host (administrators): whether each
        is on it, and the transfer in progress. ``show``: ``present``, ``missing`` or all."""
        host = self.host(host_id)
        if show not in dict(SHOW_CHOICES):
            raise BadRequest("show must be present or missing.")
        return host_image_rows(host, search, show)

    def _ready_image(self, image_id) -> Image:
        """Return the ready image ``image_id`` of the library (404 otherwise)."""
        try:
            pk = int(image_id)
        except TypeError, ValueError:
            raise NotFound("No ready image matches the given id.") from None
        image = Image.objects.filter(pk=pk, status=Image.Status.READY).first()
        if image is None:
            raise NotFound("No ready image matches the given id.")
        return image

    def push_image(self, host_id, image_id) -> Operation:
        """Send an image of the library to a host ahead of a lab start (administrators).
        Returns the operation (one already queued is reused); 409 ``refused`` with the reason
        (no archive, no daemon, not enough disk)."""
        host = self.host(host_id)
        image = self._ready_image(image_id)
        try:
            return send_image(image, host, self.user)
        except ImageTransferRefused as error:
            raise Conflict(str(error), code="refused") from None

    def remove_image(self, host_id, image_id) -> Operation:
        """Remove an image from a host; it stays in the library (administrators). Returns the
        operation; 409 ``refused`` while a deployed lab of the host uses it."""
        host = self.host(host_id)
        image = self._ready_image(image_id)
        try:
            return remove_image(image, host, self.user)
        except ImageTransferRefused as error:
            raise Conflict(str(error), code="refused") from None

    # Orphan volumes (the Volumes tab).

    def remove_volume(self, host_id, name: str) -> Operation:
        """Remove an orphan volume of a host (administrators): a volume labelled by NetStudio
        that no lab owns. Returns the operation; 404 for a volume that is not an orphan, 409
        ``refused`` when its removal is already queued."""
        host = self.host(host_id)
        if not OrphanVolume.objects.filter(host=host, name=name).exists():
            raise NotFound("No orphan volume of this host has that name.")
        try:
            return remove_orphan_volume(host, name, self.user)
        except VolumeActionRefused as error:
            raise Conflict(str(error), code="refused") from None

    # Checks (the Checks tab).

    def checks(self, host_id, status: str = "") -> QuerySet[HostCheck]:
        """Return the checks of a host, newest first (administrators); ``status`` ``ok`` or
        ``error`` keeps those."""
        host = self.host(host_id)
        if status not in CHECK_FILTERS:
            raise BadRequest("status must be ok or error.")
        checks = host.checks.all()
        if CHECK_FILTERS[status] is not None:
            checks = checks.filter(ok=CHECK_FILTERS[status])
        return checks
