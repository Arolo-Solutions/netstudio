"""Pure rules of the lab gateway.

A web forward of a lab (``web`` = http or https) gets a stable name
``<node>-<lab id>.<domain>`` and a route to the forward on the lab host. ``render_caddy``
writes the snippet Caddy imports (one site per route): Caddy, in front of NetStudio, serves
these names itself. No access check, by design: no authentication directive in the snippet; the
app keeps its own login. TLS and the common options of the sites
come from the snippet ``gateway_site`` of the main Caddyfile, imported by each site.

No ORM here: ``apps.gateway.services`` reads the database and calls these functions.
"""

import hashlib
import ipaddress
import re
from collections.abc import Iterable
from dataclasses import dataclass

#: Longest DNS label (RFC 1035).
MAX_LABEL = 63
#: Hex characters of the hash added to a label that had to be cut.
HASH_LENGTH = 6
#: Backend schemes of a web forward.
WEB_SCHEMES = ("http", "https")
#: What a host name may be in the snippet: DNS labels and dots only. Anything else could break
#: out of the Caddyfile syntax (braces, newlines, spaces).
_DNS_NAME = re.compile(
    r"^(?=.{1,253}\Z)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\Z"
)


#: The Caddyfile snippet each generated site imports: TLS (the wildcard certificate) and the
#: options common to the sites. Defined by the main Caddyfile (deploy/Caddyfile).
SITE_SNIPPET = "gateway_site"
#: How long Caddy keeps the WebSockets open after it loads a new configuration.
STREAM_CLOSE_DELAY = "5m"


@dataclass(frozen=True)
class Route:
    """One route: a gateway host name to a forward of a lab host."""

    host: str
    target: str
    tls_skip_verify: bool


def clean_domain(domain: str) -> str:
    """Return ``domain`` in lower case, without spaces or a final dot."""
    return domain.strip().lower().rstrip(".")


def gateway_label(node_name: str, lab_id: int, port: int | None = None) -> str:
    """Return the DNS label of a node of a lab: ``<node>-<lab id>``, lower case, ≤ 63 chars.

    ``port`` names a second web port of the same node: ``<node>-<port>-<lab id>`` (the first
    web port, the lowest, keeps the short name; ``services.sync.collect_routes``).

    Node names allow upper case and dashes at the ends (``NODE_NAME_VALIDATOR``); a DNS label
    does not. A label longer than 63 characters keeps the start of the node name and adds a
    short hash of the whole name, so two long names with the same start stay apart.
    """
    node = node_name.lower().strip("-") or "node"
    suffix = f"-{port}-{lab_id}" if port else f"-{lab_id}"
    if len(node) + len(suffix) <= MAX_LABEL:
        return node + suffix
    digest = hashlib.sha256(node.encode()).hexdigest()[:HASH_LENGTH]
    keep = MAX_LABEL - len(suffix) - HASH_LENGTH - 1
    return f"{node[:keep].rstrip('-')}-{digest}{suffix}"


def gateway_host(node_name: str, lab_id: int, domain: str, port: int | None = None) -> str:
    """Return the gateway host name of a node of a lab under ``domain``."""
    return f"{gateway_label(node_name, lab_id, port)}.{clean_domain(domain)}"


def is_dns_name(value: str) -> bool:
    """True for a lower-case DNS name (labels of letters, digits and hyphens, dots)."""
    return bool(_DNS_NAME.match(value))


def _host_for_url(address: str) -> str:
    """Return ``address`` ready for a URL: an IPv6 address goes in brackets.

    Raises ``ValueError`` for anything but a plain IP address (no IPv6 scope id) or a DNS name:
    the value goes into the Caddyfile snippet, where a brace or a newline would add directives.
    """
    if "%" not in address:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            pass
        else:
            return f"[{ip}]" if isinstance(ip, ipaddress.IPv6Address) else str(ip)
    name = address.lower().rstrip(".")
    if not is_dns_name(name):
        raise ValueError(f"Host address {address!r} is not an IP address or a DNS name.")
    return name


def build_route(
    *,
    node_name: str,
    lab_id: int,
    web: str,
    host_address: str,
    host_port: int,
    domain: str,
    name_port: int | None = None,
) -> Route:
    """Return the route of a web forward; ``ValueError`` when ``web`` is not http or https.

    An https backend of a lab has a self-signed certificate: Caddy does not check it.
    ``name_port`` (the node port) gives a second web forward of the same node its own name.
    """
    if web not in WEB_SCHEMES:
        raise ValueError(f"A forward with web={web!r} has no gateway route.")
    if not isinstance(host_port, int) or not 1 <= host_port <= 65535:
        raise ValueError(f"Host port {host_port!r} is not a port.")
    host = gateway_host(node_name, lab_id, domain, name_port)
    if not is_dns_name(host):
        raise ValueError(f"Gateway name {host!r} is not a DNS name.")
    return Route(
        host=host,
        target=f"{web}://{_host_for_url(host_address)}:{host_port}",
        tls_skip_verify=web == "https",
    )


def _site(route: Route) -> list[str]:
    """Return the Caddyfile lines of the site of ``route``.

    ``flush_interval -1``: answers are streamed at once (SSE of the lab apps).
    ``stream_close_delay``: every sync loads the whole configuration again, and Caddy then
    closes the open WebSockets of every site at once unless told to wait; with the delay, a
    console open on one lab outlives the changes of the others. An https backend has the
    self-signed certificate of a lab app: Caddy does not check it.
    """
    lines = [f"{route.host} {{", f"\timport {SITE_SNIPPET}", f"\treverse_proxy {route.target} {{"]
    if route.tls_skip_verify:
        lines += ["\t\ttransport http {", "\t\t\ttls_insecure_skip_verify", "\t\t}"]
    lines += ["\t\tflush_interval -1", f"\t\tstream_close_delay {STREAM_CLOSE_DELAY}", "\t}", "}"]
    return lines


def render_caddy(routes: Iterable[Route]) -> str:
    """Return the snippet Caddy imports for ``routes``, stable for the same input."""
    lines = [
        "# Written by NetStudio (apps.gateway). Do not edit: it is rewritten on every change.",
        "# One site per web forward of a running lab; no access check.",
    ]
    for route in sorted(routes, key=lambda route: route.host):
        lines += ["", *_site(route)]
    return "\n".join(lines) + "\n"
