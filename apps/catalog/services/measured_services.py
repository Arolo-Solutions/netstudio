"""The management services of SR Linux, cEOS and XRd, as measured on the lab host (2026-11-06).

The same values as the shipped
templates (``reference_data.json`` of migration ``catalog.0004``); the demo seed gives them to
its templates, so a ``seed_demo`` run does not bring them back to SSH alone.
"""

CEOS_GNMI = (
    'printf "configure\\nmanagement api gnmi\\ntransport grpc default\\nend\\nwrite memory\\n"'
    " | Cli -p 15"
)
XRD_GNMI = (
    "bash -c '. /pkg/bin/ztp_helper.sh && "
    'xrapply_string "grpc\\n port 57400\\n no-tls\\n address-family dual\\n!"'
    "'"
)


def _service(service: str, port: int, protocol: str, on: bool, enable: str = "") -> dict:
    """Return one service as ``save_template`` takes it."""
    return {
        "service": service,
        "port": port,
        "protocol": protocol,
        "default_on": on,
        "enable": enable,
    }


#: kind -> services, in the order of the form.
MEASURED_SERVICES = {
    "nokia_srlinux": [
        _service("ssh", 22, "tcp", True),
        _service("gnmi", 57400, "tcp", True),
        _service("netconf", 830, "tcp", True),
        _service("api", 443, "tcp", False),
        _service("snmp", 161, "udp", False),
    ],
    "arista_ceos": [
        _service("ssh", 22, "tcp", True),
        _service("gnmi", 6030, "tcp", True, CEOS_GNMI),
        _service("netconf", 830, "tcp", True),
        _service("api", 443, "tcp", False),
    ],
    "cisco_xrd": [
        _service("ssh", 22, "tcp", True),
        _service("gnmi", 57400, "tcp", True, XRD_GNMI),
        _service("netconf", 830, "tcp", True),
    ],
}
