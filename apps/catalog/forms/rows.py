"""Repeated rows of the template form: environment variables, management services, port
forwards, volumes.

The page posts each column as a repeated input (``env_key``, ``env_value``...), one value per
row; "Add" clones an empty row in the browser and the trash button removes one. A row whose
inputs are all empty is ignored. Each row is checked on its own, then against the other rows
(duplicates), and its errors are shown on the input they concern.
"""

import re
from dataclasses import dataclass, field

from django.http import QueryDict

from apps.catalog.models.template_env import ENV_KEY
from apps.catalog.models.template_port_forward import TemplatePortForward
from apps.catalog.models.template_service import TemplateService
from apps.catalog.models.template_volume import is_valid_mount_path

_VOLUME_NAME = re.compile(r"^[a-z0-9_-]+\Z")
#: A port as typed: ASCII digits only (``"²".isdigit()`` is true, ``int("²")`` fails).
_PORT = re.compile(r"[0-9]{1,5}")
_SLUG_HELP = "Use lowercase letters, digits, hyphens and underscores."


@dataclass
class Row:
    """The submitted values of one row and the errors on its inputs."""

    values: dict[str, str]
    errors: dict[str, str] = field(default_factory=dict)


class RowSet:
    """A list of rows posted as repeated inputs named ``<prefix>_<column>``."""

    prefix = ""
    columns: tuple[str, ...] = ()
    #: Shown above the rows when the set itself is refused (not a single row).
    error = ""

    def __init__(self, data: QueryDict | None = None, initial: list[dict] | None = None) -> None:
        """Read the rows from ``data`` (a POST), else from ``initial`` (saved values)."""
        self.is_bound = data is not None
        if data is not None:
            columns = [data.getlist(f"{self.prefix}_{name}") for name in self.columns]
            count = max((len(values) for values in columns), default=0)
            rows = [
                {
                    name: (values[index] if index < len(values) else "").strip()
                    for name, values in zip(self.columns, columns, strict=True)
                }
                for index in range(count)
            ]
            self.rows = [Row(values) for values in rows if any(values.values())]
        else:
            self.rows = [
                Row({name: str(values.get(name, "")) for name in self.columns})
                for values in initial or []
            ]
        self.cleaned: list[dict] = []

    def is_valid(self) -> bool:
        """Check every row and the duplicates; fill ``cleaned``."""
        self.cleaned = []
        for row in self.rows:
            cleaned = self.clean_row(row)
            if not row.errors:
                self.cleaned.append(cleaned)
        self.check_duplicates()
        return not self.error and not any(row.errors for row in self.rows)

    def clean_row(self, row: Row) -> dict:
        """Return the typed values of ``row``; put the problems in ``row.errors``."""
        raise NotImplementedError

    def check_duplicates(self) -> None:
        """Flag rows that repeat another one (nothing by default)."""

    def flag_duplicates(self, key, column: str, message: str) -> None:
        """Flag on ``column`` every row whose ``key(values)`` was seen in an earlier row."""
        seen = set()
        for row in self.rows:
            value = key(row.values)
            if value in seen and column not in row.errors:
                row.errors[column] = message
            seen.add(value)

    @property
    def has_errors(self) -> bool:
        """True when a row or the set has an error (after ``is_valid``)."""
        return bool(self.error) or any(row.errors for row in self.rows)


class EnvRows(RowSet):
    """Default environment variables: ``KEY`` and value."""

    prefix = "env"
    columns = ("key", "value")

    def clean_row(self, row: Row) -> dict:
        """The key is a shell variable name; the value is free text."""
        key, value = row.values["key"], row.values["value"]
        if not key:
            row.errors["key"] = "Enter the variable name."
        elif len(key) > 100 or not ENV_KEY.match(key):
            row.errors["key"] = "Use letters, digits and underscores, not starting with a digit."
        if len(value) > 1000:
            row.errors["value"] = "1000 characters at most."
        return {"key": key, "value": value}

    def check_duplicates(self) -> None:
        """A variable is set once."""
        self.flag_duplicates(lambda v: v["key"], "key", "This variable is already set above.")


class PortForwardRows(RowSet):
    """Default port forwards: port, protocol, description, web app (issue #4)."""

    prefix = "fwd"
    columns = ("port", "protocol", "description", "web")

    def __init__(self, data: QueryDict | None = None, initial: list[dict] | None = None) -> None:
        """Ignore a row left with only its default protocol: it is an empty row."""
        super().__init__(data, initial)
        if self.is_bound:
            self.rows = [
                row
                for row in self.rows
                if row.values["port"] or row.values["description"] or not row.values["protocol"]
            ]

    def clean_row(self, row: Row) -> dict:
        """Port 1 to 65535, protocol tcp or udp."""
        port, protocol = row.values["port"], row.values["protocol"]
        number = int(port) if _PORT.fullmatch(port) else 0
        if not 1 <= number <= 65535:
            row.errors["port"] = "Enter a port from 1 to 65535."
        if protocol not in TemplatePortForward.Protocol.values:
            row.errors["protocol"] = "Choose tcp or udp."
        if len(row.values["description"]) > 100:
            row.errors["description"] = "100 characters at most."
        cleaned = {"port": number, "protocol": protocol, "description": row.values["description"]}
        # No web posted (a page or an API call without the column): the port keeps its web.
        web = row.values["web"]
        if web:
            if web not in TemplatePortForward.Web.values:
                row.errors["web"] = "Choose none, http or https."
            elif web != TemplatePortForward.Web.NONE and protocol == "udp":
                row.errors["web"] = "A UDP port is never a web app."
            cleaned["web"] = web
        return cleaned

    def check_duplicates(self) -> None:
        """A port and protocol pair is forwarded once."""
        self.flag_duplicates(
            lambda v: (v["port"].lstrip("0"), v["protocol"]),
            "port",
            "This port is already in the list.",
        )


#: Longest ``enable`` text of a service.
MAX_ENABLE = 4000


class ServiceRows(RowSet):
    """Management services: service, port, protocol, ticked on new nodes, enable commands."""

    prefix = "svc"
    columns = ("service", "port", "protocol", "default_on", "enable")

    def __init__(self, data: QueryDict | None = None, initial: list[dict] | None = None) -> None:
        """Ignore a row with no service, port nor commands: its selects alone make it empty."""
        if initial is not None:
            initial = [
                {**row, "default_on": "yes" if row.get("default_on", True) else "no"}
                for row in initial
            ]
        super().__init__(data, initial)
        if self.is_bound:
            self.rows = [
                row
                for row in self.rows
                if row.values["service"] or row.values["port"] or row.values["enable"]
            ]

    def clean_row(self, row: Row) -> dict:
        """A known service, port 1 to 65535, tcp or udp, yes or no, commands of 4000 at most."""
        values = row.values
        if values["service"] not in TemplateService.Service.values:
            row.errors["service"] = "Choose a service."
        number = int(values["port"]) if _PORT.fullmatch(values["port"]) else 0
        if not 1 <= number <= 65535:
            row.errors["port"] = "Enter a port from 1 to 65535."
        if values["protocol"] not in TemplateService.Protocol.values:
            row.errors["protocol"] = "Choose tcp or udp."
        if values["default_on"] not in ("yes", "no"):
            row.errors["default_on"] = "Choose yes or no."
        # The browser posts CRLF but counts a line break once under maxlength.
        enable = values["enable"].replace("\r\n", "\n")
        if len(enable) > MAX_ENABLE:
            row.errors["enable"] = f"{MAX_ENABLE} characters at most."
        elif "${" in enable:
            # The daemon reads ``${...}`` as a placeholder of the provisioning.
            row.errors["enable"] = "Write $VAR, not ${VAR}: ${...} is kept for NetStudio."
        return {
            "service": values["service"],
            "port": number,
            "protocol": values["protocol"],
            "default_on": values["default_on"] != "no",
            "enable": enable,
        }

    def check_duplicates(self) -> None:
        """A service is listed once; a port and protocol pair is used by one service."""
        self.flag_duplicates(
            lambda v: v["service"], "service", "This service is already in the list."
        )
        self.flag_duplicates(
            lambda v: (v["port"].lstrip("0"), v["protocol"]),
            "port",
            "Another service already uses this port.",
        )


def flag_service_ports(forwards: PortForwardRows, services: ServiceRows) -> None:
    """Flag a free forward whose port and protocol a management service of the form has: the
    service already forwards it (``default_forwards`` keeps it once)."""
    taken = {(row.values["port"].lstrip("0"), row.values["protocol"]) for row in services.rows}
    for row in forwards.rows:
        key = (row.values["port"].lstrip("0"), row.values["protocol"])
        if key in taken and "port" not in row.errors:
            row.errors["port"] = "A management service above already forwards this port."


class VolumeRows(RowSet):
    """Default volumes of an app: name and mount path."""

    prefix = "vol"
    columns = ("name", "path")

    def clean_row(self, row: Row) -> dict:
        """The name is a slug; the path is absolute and not ``/``."""
        name, path = row.values["name"], row.values["path"]
        if not name:
            row.errors["name"] = "Enter the volume name."
        elif len(name) > 63 or not _VOLUME_NAME.match(name):
            row.errors["name"] = _SLUG_HELP
        if not path:
            row.errors["path"] = "Enter the mount path."
        elif len(path) > 255 or not is_valid_mount_path(path):
            row.errors["path"] = "Enter an absolute path other than /, for example /var/lib/data."
        return {"name": name, "path": path}

    def check_duplicates(self) -> None:
        """Names and paths are unique per template."""
        self.flag_duplicates(lambda v: v["name"], "name", "This name is already used above.")
        self.flag_duplicates(lambda v: v["path"], "path", "This path is already used above.")

    def refuse_for(self, category_label: str) -> None:
        """Refuse every row: the template is not an app."""
        if self.rows:
            self.error = f"Only apps have volumes, not a {category_label.lower()}."
