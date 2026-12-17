"""Models of the hosts app, one file per model."""

from apps.hosts.models.daemon_credential import DaemonCredential
from apps.hosts.models.enrollment_token import EnrollmentToken
from apps.hosts.models.external_network import HostExternalNetwork
from apps.hosts.models.host import Host
from apps.hosts.models.host_check import HostCheck
from apps.hosts.models.host_image import HostImage
from apps.hosts.models.host_sample import HostSample
from apps.hosts.models.node_sample import NodeSample
from apps.hosts.models.orphan_volume import OrphanVolume
from apps.hosts.models.unmanaged_lab import UnmanagedLab

__all__ = [
    "DaemonCredential",
    "EnrollmentToken",
    "Host",
    "HostCheck",
    "HostExternalNetwork",
    "HostImage",
    "HostSample",
    "NodeSample",
    "OrphanVolume",
    "UnmanagedLab",
]
