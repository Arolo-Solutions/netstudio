"""gunicorn settings of the NetStudio image.

Threaded workers: each online daemon holds a request open for up to 25 s on the job long-poll
(``GET /daemon/v1/jobs/next?wait=25``), so sync workers would run out with a few hosts.
The other long waits (MCP ``wait_operation``, the output read of a web terminal, the terminal
poll of a daemon) share one pool of ``API_WAITS_TOTAL`` threads, a quarter of
workers x threads by default: the rest stays free for the pages and the short calls.
Upload chunks reach gunicorn whole (Caddy buffers them) and image archives are served by Caddy
(X-Accel-Redirect), so no request holds a thread for long transfers except the daemon
binaries of ``/install/``. Every value can be changed from the environment.
"""

import os

bind = os.getenv("GUNICORN_BIND", "0.0.0.0:8000")
worker_class = "gthread"
workers = int(os.getenv("GUNICORN_WORKERS", "3"))
threads = int(os.getenv("GUNICORN_THREADS", "16"))
# Longer than the long-poll (25 s) and than an upload chunk written to disk.
timeout = int(os.getenv("GUNICORN_TIMEOUT", "60"))
graceful_timeout = int(os.getenv("GUNICORN_GRACEFUL_TIMEOUT", "30"))
keepalive = int(os.getenv("GUNICORN_KEEPALIVE", "5"))
# Caddy is the only client; it sets X-Forwarded-Proto (SECURE_PROXY_SSL_HEADER).
forwarded_allow_ips = os.getenv("GUNICORN_FORWARDED_ALLOW_IPS", "*")
# Errors to stderr. No access log: it would hold every daemon poll; Caddy can keep
# one with its `log` directive.
accesslog = None
errorlog = "-"
loglevel = os.getenv("LOG_LEVEL", "INFO").lower()
# gunicorn 26 opens a control socket in <cwd>/.gunicorn by default; /app belongs to root and
# the server runs as netstudio, so it fails at start. Nothing uses `gunicornc`: off.
control_socket_disable = True
