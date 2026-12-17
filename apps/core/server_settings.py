"""The settings of this server, read-only, for administrators.

One list, the same for the Settings page, ``GET /api/v1/settings`` and the MCP tool
``get_settings``. Only the settings named here are shown (an allow-list, so a setting added
later stays hidden until someone adds it). A secret shows only whether it is set, never its
value; a URL shows with its password masked. Each row says whether the value comes from
the environment (``.env``) or from the default of ``config/settings.py``.
"""

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from django.conf import settings

#: Kinds of row. ``value``: shown as is; ``url``: shown with its password masked; ``secret``:
#: only "set" or "not set".
VALUE, URL, SECRET = "value", "url", "secret"

#: What replaces the password of a URL.
MASK = "***"


@dataclass(frozen=True)
class Item:
    """One setting: its environment names, how to read it, what it does."""

    name: str
    description: str
    # Attribute of ``django.conf.settings``; None reads the environment only (a setting of
    # another service, such as Caddy's GATEWAY_TLS).
    attr: str | None = None
    kind: str = VALUE
    # Other environment names that set it (the old AGENT_* names of the daemon settings).
    aliases: tuple[str, ...] = ()
    # Value shown when ``attr`` is None and the environment does not set it.
    default: str = ""
    # Shown value from the read one (a unit, a computed form).
    shown: object = None


@dataclass(frozen=True)
class Group:
    """A titled group of settings."""

    title: str
    items: tuple[Item, ...]


def _daemon(name: str, description: str, **kwargs) -> Item:
    """A daemon setting: ``DAEMON_<name>``, also read as ``AGENT_<name>``."""
    return Item(f"DAEMON_{name}", description, aliases=(f"AGENT_{name}",), **kwargs)


GROUPS: tuple[Group, ...] = (
    Group(
        "Server",
        (
            Item(
                "NETSTUDIO_PUBLIC_URL",
                "Address of NetStudio for the lab host daemons and the links it gives.",
                "NETSTUDIO_PUBLIC_URL",
            ),
            Item("ALLOWED_HOSTS", "Names this server answers to.", "ALLOWED_HOSTS"),
            Item("DEBUG", "Development mode. Off on a server.", "DEBUG"),
            Item("DISPLAY_TIME_ZONE", "Time zone of the dates shown.", "DISPLAY_TIME_ZONE"),
            Item("LOG_LEVEL", "Level of the server logs.", "LOG_LEVEL"),
            Item(
                "TRUST_X_FORWARDED_FOR",
                "Take the client address from the X-Forwarded-For header Caddy writes.",
                "TRUST_X_FORWARDED_FOR",
            ),
            Item("SECRET_KEY", "Signing key of the sessions.", "SECRET_KEY", SECRET),
            Item(
                "FIELD_ENCRYPTION_KEY",
                "Key of the encrypted fields (registry, Git and source secrets).",
                "FIELD_ENCRYPTION_KEY",
                SECRET,
            ),
            Item(
                "FIELD_ENCRYPTION_OLD_KEYS",
                "Former keys, kept to read what they encrypted.",
                "FIELD_ENCRYPTION_OLD_KEYS",
                SECRET,
            ),
        ),
    ),
    Group(
        "Database, broker and cache",
        (
            Item("DB_HOST", "Database server.", shown=lambda s: s.DATABASES["default"]["HOST"]),
            Item("DB_PORT", "Database port.", shown=lambda s: s.DATABASES["default"]["PORT"]),
            Item("DB_NAME", "Database name.", shown=lambda s: s.DATABASES["default"]["NAME"]),
            Item("DB_USER", "Database user.", shown=lambda s: s.DATABASES["default"]["USER"]),
            Item(
                "DB_PASSWORD",
                "Password of the database user.",
                kind=SECRET,
                shown=lambda s: s.DATABASES["default"]["PASSWORD"],
            ),
            Item(
                "DB_CONN_MAX_AGE",
                "Seconds a database connection is kept.",
                shown=lambda s: s.DATABASES["default"]["CONN_MAX_AGE"],
            ),
            Item("CELERY_BROKER_URL", "Task broker.", "CELERY_BROKER_URL", URL),
            Item(
                "CACHE_URL",
                "Shared cache of the rate limits. Empty: each process counts alone.",
                "CACHE_URL",
                URL,
            ),
        ),
    ),
    Group(
        "Sign-in (SSO)",
        (
            Item(
                "OIDC_RP_CLIENT_ID",
                "Client of NetStudio at the provider. Empty: SSO is off.",
                "OIDC_RP_CLIENT_ID",
            ),
            Item(
                "OIDC_RP_CLIENT_SECRET",
                "Secret of that client.",
                "OIDC_RP_CLIENT_SECRET",
                SECRET,
            ),
            Item(
                "OIDC_PROVIDER_NAME",
                'Name on the sign-in button. Empty: "SSO".',
                "OIDC_PROVIDER_NAME",
            ),
            Item(
                "OIDC_OP_DISCOVERY_ENDPOINT",
                "Discovery document of the provider.",
                kind=URL,
            ),
            Item("OIDC_RP_SCOPES", "Scopes asked of the provider.", "OIDC_RP_SCOPES"),
            Item("OIDC_RP_SIGN_ALGO", "Signature of the ID tokens.", "OIDC_RP_SIGN_ALGO"),
            Item("OIDC_TIMEOUT", "Seconds to wait for the provider.", "OIDC_TIMEOUT"),
        ),
    ),
    Group(
        "Lab gateway",
        (
            Item(
                "GATEWAY_DOMAIN",
                "Domain of the lab web app names (https://<node>-<lab>.<domain>). Empty: the"
                " gateway is off.",
                "GATEWAY_DOMAIN",
            ),
            Item(
                "GATEWAY_TLS",
                "Certificate of the gateway names, read by Caddy: internal (Caddy's authority)"
                " or files.",
                default="internal",
            ),
            Item(
                "GATEWAY_CADDY_ADMIN",
                "Caddy admin API the worker loads the routes into. Empty: no load.",
                "GATEWAY_CADDY_ADMIN",
            ),
            Item(
                "GATEWAY_CADDYFILE",
                "Main Caddyfile the worker sends to Caddy.",
                "GATEWAY_CADDYFILE",
            ),
            Item(
                "GATEWAY_CONFIG_DIR",
                "Folder of the routes snippet, shared with Caddy.",
                "GATEWAY_CONFIG_DIR",
            ),
        ),
    ),
    Group(
        "Lab host daemons",
        (
            _daemon("MIN_VERSION", "Oldest daemon version accepted.", attr="DAEMON_MIN_VERSION"),
            _daemon(
                "LATEST_VERSION",
                "Version offered as an update.",
                attr="DAEMON_LATEST_VERSION",
            ),
            Item(
                "DAEMON_SELF_UPDATE",
                "Update the daemons from NetStudio.",
                "DAEMON_SELF_UPDATE",
            ),
            Item(
                "DAEMON_UPGRADE_TIMEOUT",
                "Seconds to wait for an updated daemon.",
                "DAEMON_UPGRADE_TIMEOUT",
            ),
            Item(
                "NETSTUDIO_DAEMON_CA_CERT",
                "Path, on the lab hosts, of the root certificate of the server's authority.",
                "DAEMON_CA_CERT",
            ),
            _daemon(
                "RESULT_MAX_MB",
                "Largest job result of a daemon, in MB.",
                attr="DAEMON_RESULT_MAX_BYTES",
                shown=lambda s: s.DAEMON_RESULT_MAX_BYTES // (1024 * 1024),
            ),
            _daemon(
                "RATE_LIMIT_PER_HOST",
                "Daemon calls per host per minute (0: no limit).",
                attr="DAEMON_RATE_LIMIT_PER_HOST",
            ),
            _daemon(
                "RATE_LIMIT_ENROLL",
                "Enrollments per address per minute.",
                attr="DAEMON_RATE_LIMIT_ENROLL",
            ),
        ),
    ),
    Group(
        "Images and Git",
        (
            Item("IMAGE_STORE", "Folder of the image library.", "IMAGE_STORE"),
            Item(
                "IMAGE_STORE_QUOTA_GB",
                "Disk space of the image library, in GB.",
                "IMAGE_STORE_QUOTA_GB",
            ),
            Item("IMAGE_ARCH", "Architecture pulled from multi-arch images.", "IMAGE_ARCH"),
            Item(
                "IMAGE_BUILD_TIMEOUT_MINUTES",
                "Time limit of an image build.",
                "IMAGE_BUILD_TIMEOUT_MINUTES",
            ),
            Item(
                "IMAGE_BUILD_MAX_VENDOR_GB",
                "Largest vendor file accepted, in GB.",
                "IMAGE_BUILD_MAX_VENDOR_GB",
            ),
            Item("GIT_WORKDIR", "Folder of the Git working copies.", "GIT_WORKDIR"),
            Item("GIT_TIMEOUT", "Seconds of one Git call.", "GIT_TIMEOUT"),
        ),
    ),
    Group(
        "Terminals and captures",
        (
            Item(
                "TERMINAL_PER_USER",
                "Open terminals per user (0: terminals off).",
                "TERMINAL_PER_USER",
            ),
            Item(
                "TERMINAL_IDLE_MINUTES",
                "An idle terminal closes after this.",
                "TERMINAL_IDLE_MINUTES",
            ),
            Item(
                "TERMINAL_MAX_MINUTES",
                "Longest terminal session.",
                "TERMINAL_MAX_MINUTES",
            ),
            Item(
                "TERMINAL_RETENTION_DAYS",
                "Days an ended session is kept.",
                "TERMINAL_RETENTION_DAYS",
            ),
            Item(
                "CAPTURE_PER_USER",
                "Running captures per user (0: captures off).",
                "CAPTURE_PER_USER",
            ),
            Item(
                "CAPTURE_MAX_MINUTES",
                "Longest capture (1 to 30).",
                "CAPTURE_MAX_MINUTES",
            ),
            Item("CAPTURE_MAX_MB", "Largest capture file, in MB.", "CAPTURE_MAX_MB"),
            Item("CAPTURE_KEEP_DAYS", "Days a capture file is kept.", "CAPTURE_KEEP_DAYS"),
        ),
    ),
    Group(
        "API and MCP",
        (
            Item(
                "API_RATE_LIMIT_PER_TOKEN",
                "Calls per API token per minute (0: no limit).",
                "API_RATE_LIMIT_PER_TOKEN",
            ),
            Item(
                "API_RATE_LIMIT_PER_USER",
                "Calls of all the tokens of a user per minute.",
                "API_RATE_LIMIT_PER_USER",
            ),
            Item(
                "API_WAITS_PER_USER",
                "MCP waits of one user at once (0: no wait).",
                "API_WAITS_PER_USER",
            ),
        ),
    ),
)


def mask_url(url: str) -> str:
    """Return ``url`` with its password replaced by ``***`` (the user name is kept)."""
    try:
        parts = urlsplit(url)
        password, port_number = parts.password, parts.port
    except ValueError:
        return MASK if url else ""
    if not password:
        return url
    user = parts.username or ""
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = f":{port_number}" if port_number else ""
    return urlunsplit(parts._replace(netloc=f"{user}:{MASK}@{host}{port}"))


def _text(value: object) -> str:
    """Return ``value`` as shown: booleans in lower case, lists joined, paths as text."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    if isinstance(value, Path):
        return str(value)
    return "" if value is None else str(value)


def _from_env(item: Item) -> bool:
    """True when the environment sets the setting (its name or an alias, not empty)."""
    return any(os.environ.get(name, "") != "" for name in (item.name, *item.aliases))


def _read(item: Item) -> object:
    """Return the value in force of ``item``."""
    if item.shown is not None:
        return item.shown(settings)
    if item.attr is not None:
        return getattr(settings, item.attr, "")
    return os.environ.get(item.name, "") or item.default


def row(item: Item) -> dict:
    """Return one setting as shown: name, value (or ``set`` for a secret), origin, text."""
    value = _text(_read(item))
    shown: dict = {
        "name": item.name,
        "kind": item.kind,
        "origin": "env" if _from_env(item) else "default",
        "description": item.description,
    }
    if item.kind == SECRET:
        shown["set"] = bool(value)
    elif item.kind == URL:
        shown["value"] = mask_url(value)
    else:
        shown["value"] = value
    return shown


def server_settings() -> list[dict]:
    """Return the groups of settings, each with its rows (``row``)."""
    return [
        {"title": group.title, "settings": [row(item) for item in group.items]} for group in GROUPS
    ]
