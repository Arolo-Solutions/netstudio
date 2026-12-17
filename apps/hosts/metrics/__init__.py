"""Resource history of the hosts and of the lab nodes: samples, charts, use by lab.

Was the app ``apps.metrics`` until 2026-11-12. The models ``HostSample`` and ``NodeSample`` live
in ``apps.hosts.models``; this package holds the rest: ``payloads`` (stats report of the
daemon), ``services``, ``views`` and ``urls`` (namespace ``metrics``, under ``/metrics/``) and
``tasks`` (``compact_samples``). Templates: ``templates/host_sample/`` and
``templates/node_sample/``. Tests: ``apps/hosts/tests/metrics/``.
"""
