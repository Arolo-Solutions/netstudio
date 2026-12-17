"""Health probe of the web container (docker-compose.yml), on ``/health/``.

Calls gunicorn inside the container with a ``Host`` header that Django accepts whatever the
public domain is: the host of ``NETSTUDIO_PUBLIC_URL``, which the settings always add to
``ALLOWED_HOSTS`` (the variable itself may be left empty), else the first name of
``ALLOWED_HOSTS``, else ``localhost``. Exit 0 when the answer is 200.
"""

import os
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit


def probe_host() -> str:
    """Return the ``Host`` header of the probe, a name the settings allow."""
    public = urlsplit(os.getenv("NETSTUDIO_PUBLIC_URL", "").strip())
    if public.scheme and public.hostname:
        return f"[{public.hostname}]" if ":" in public.hostname else public.hostname
    hosts = [h.strip() for h in os.getenv("ALLOWED_HOSTS", "").split(",") if h.strip()]
    return hosts[0].lstrip(".") if hosts and hosts[0] != "*" else "localhost"


def main() -> int:
    """Return 0 when ``/health/`` answers 200, 1 otherwise."""
    port = os.getenv("GUNICORN_BIND", "0.0.0.0:8000").rpartition(":")[2]
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/health/", headers={"Host": probe_host()}
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return 0 if response.status == 200 else 1
    except (urllib.error.URLError, OSError) as exc:
        print(f"healthcheck: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
