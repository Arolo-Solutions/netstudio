"""Reading the host facts reported by the daemon (``Host.facts``, ``HostCheck.facts``).

The facts are a flat JSON object. This module is the only place that knows its keys, so that
the pages read typed values:

- ``cpu_count`` (int), ``cpu_percent`` (number, 0-100): CPU cores and use.
- ``memory_total_bytes``, ``memory_free_bytes``, ``disk_total_bytes``, ``disk_free_bytes``
  (int): memory and the disk that holds Docker's data.
- ``kernel`` (str).
- ``docker_ok`` (bool), ``docker_error`` (str): whether Docker answers (``error`` status otherwise).
- ``isolation_ok`` (bool), ``isolation_error`` (str): whether lab isolation can work on the
  host, checked by the daemon at start-up; missing until checked.
- ``virtualization`` (str, what ``systemd-detect-virt`` prints: ``none``, ``kvm``, ``lxc``...),
  ``user_namespace`` (bool, the daemon runs in a user namespace: an unprivileged container) and
  ``kvm`` (bool, ``/dev/kvm`` exists): whether lab containers and VM-based images can run
 . Missing from daemons older than these keys: nothing is assumed then.
- ``destroy_checks_lab_id`` (bool): the daemon reads the ``lab_id`` of ``lab.destroy`` and
  refuses to remove what another lab holds. Not a fact of the host: what this daemon accepts.
  NetStudio sends the key only when it is true (an older daemon refuses an unknown key).
- In a ``HostCheck`` only: ``daemon_version``, ``docker_version``, ``clab_version`` (str), the
  versions at the time of the check.
"""

from dataclasses import dataclass
from typing import Any

GB = 1024**3
#: ``systemd-detect-virt`` values that name a container, not a virtual machine.
CONTAINER_VIRT = frozenset(
    {
        "openvz",
        "lxc",
        "lxc-libvirt",
        "systemd-nspawn",
        "docker",
        "podman",
        "rkt",
        "wsl",
        "proot",
        "pouch",
        "container-other",
    }
)


def _number(value: Any) -> float | None:
    """Return ``value`` as a number, or None when it is not one."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value


@dataclass(frozen=True)
class Usage:
    """A used / total pair, for the meters of the host pages."""

    used: float
    total: float
    unit: str

    @property
    def percent(self) -> int:
        """Return the used share, 0-100."""
        if self.total <= 0:
            return 0
        return max(0, min(100, round(self.used / self.total * 100)))

    @property
    def step(self) -> int:
        """Return the percentage rounded to 5, for the ``ns-w-<n>`` width class of a meter."""
        return round(self.percent / 5) * 5

    @property
    def high(self) -> bool:
        """Return True above 75 %, when the meter turns amber."""
        return self.percent > 75


#: The inotify instances and watches one Cisco XRd needs at start (its own error message).
XRD_INOTIFY = 4000

#: The fix to give: the limits XRd advises, kept across reboots.
INOTIFY_FIX = (
    "fs.inotify.max_user_instances = 64000 and fs.inotify.max_user_watches = 64000 or more"
    " in /etc/sysctl.d/, then sysctl --system"
)


def _count(value: Any) -> int | None:
    """Return ``value`` as a whole number of 0 or more, or None."""
    number = _number(value)
    return int(number) if number is not None and number >= 0 else None


@dataclass(frozen=True)
class HostFacts:
    """Typed view of a facts object; every value is None when it was not reported."""

    cpu_count: int | None
    cpu_percent: float | None
    memory_total_bytes: int | None
    memory_free_bytes: int | None
    disk_total_bytes: int | None
    disk_free_bytes: int | None
    kernel: str
    docker_ok: bool | None
    docker_error: str
    isolation_ok: bool | None
    isolation_error: str
    virtualization: str
    user_namespace: bool | None
    kvm: bool | None
    inotify_instances: int | None
    inotify_watches: int | None
    destroy_checks_lab_id: bool
    daemon_version: str
    docker_version: str
    clab_version: str

    @classmethod
    def from_json(cls, data: Any) -> HostFacts:
        """Read ``data`` (a dict, or anything else for no facts)."""
        data = data if isinstance(data, dict) else {}
        docker_ok = data.get("docker_ok")
        isolation_ok = data.get("isolation_ok")
        user_namespace = data.get("user_namespace")
        kvm = data.get("kvm")
        cpu_count = _number(data.get("cpu_count"))
        return cls(
            cpu_count=int(cpu_count) if cpu_count is not None else None,
            cpu_percent=_number(data.get("cpu_percent")),
            memory_total_bytes=_number(data.get("memory_total_bytes")),
            memory_free_bytes=_number(data.get("memory_free_bytes")),
            disk_total_bytes=_number(data.get("disk_total_bytes")),
            disk_free_bytes=_number(data.get("disk_free_bytes")),
            kernel=str(data.get("kernel") or ""),
            docker_ok=docker_ok if isinstance(docker_ok, bool) else None,
            docker_error=str(data.get("docker_error") or ""),
            isolation_ok=isolation_ok if isinstance(isolation_ok, bool) else None,
            isolation_error=str(data.get("isolation_error") or ""),
            virtualization=str(data.get("virtualization") or ""),
            user_namespace=user_namespace if isinstance(user_namespace, bool) else None,
            kvm=kvm if isinstance(kvm, bool) else None,
            inotify_instances=_count(data.get("inotify_max_user_instances")),
            inotify_watches=_count(data.get("inotify_max_user_watches")),
            destroy_checks_lab_id=data.get("destroy_checks_lab_id") is True,
            daemon_version=str(data.get("daemon_version") or ""),
            docker_version=str(data.get("docker_version") or ""),
            clab_version=str(data.get("clab_version") or ""),
        )

    @property
    def in_container(self) -> bool:
        """Return True when the host is a container (LXC, Docker...), not a VM or a server.

        Lab images may fail to unpack there (an unprivileged container cannot set the
        ``security.*`` extended attributes some images carry). Unknown is not a container.
        """
        return self.virtualization in CONTAINER_VIRT or self.user_namespace is True

    @property
    def no_kvm(self) -> bool:
        """Return True when the daemon reported that ``/dev/kvm`` is missing (None: unknown)."""
        return self.kvm is False

    def inotify_short(self, xrd_nodes: int) -> bool:
        """Return True when the inotify limits the daemon reported are below what
        ``xrd_nodes`` Cisco XRd need (``XRD_INOTIFY`` instances and watches each): they abort at
        start ("Insufficient inotify resources"). Unknown limits are not short."""
        need = XRD_INOTIFY * xrd_nodes
        return xrd_nodes > 0 and any(
            limit is not None and limit < need
            for limit in (self.inotify_instances, self.inotify_watches)
        )

    @property
    def has_resources(self) -> bool:
        """Return True when CPU, memory and disk were all reported."""
        return None not in (self.cpu_percent, self.memory_total_bytes, self.disk_total_bytes)

    @property
    def cpu(self) -> Usage | None:
        """Return the CPU use in percent."""
        if self.cpu_percent is None:
            return None
        return Usage(round(self.cpu_percent), 100, " %")

    @property
    def memory(self) -> Usage | None:
        """Return the memory use in GB."""
        return _usage_gb(self.memory_total_bytes, self.memory_free_bytes)

    @property
    def disk(self) -> Usage | None:
        """Return the disk use in GB."""
        return _usage_gb(self.disk_total_bytes, self.disk_free_bytes)

    @property
    def memory_free_gb(self) -> int | None:
        """Return the free memory in whole GB."""
        return _gb(self.memory_free_bytes)

    @property
    def disk_free_gb(self) -> int | None:
        """Return the free disk space in whole GB."""
        return _gb(self.disk_free_bytes)


def _gb(value: float | None) -> int | None:
    """Return ``value`` bytes in whole GB."""
    return None if value is None else round(value / GB)


def _usage_gb(total: float | None, free: float | None) -> Usage | None:
    """Return a used / total pair in GB, or None when either value is missing."""
    if total is None or free is None:
        return None
    return Usage(round((total - free) / GB), round(total / GB), " GB")
