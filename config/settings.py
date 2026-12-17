"""Django settings for NetStudio.

Every value comes from the environment. A required variable is read with
``os.environ[...]`` so that a missing value fails at start-up. Locally the ``Makefile`` loads
``.env`` and derives the ports of the slot from ``DEV_SLOT`` (development plan 1.1).
"""

import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

from celery.schedules import crontab
from django.core.exceptions import ImproperlyConfigured

from apps.core.edition import apply_settings, load_edition
from config.oidc import provider_endpoints


def env_bool(name: str, default: bool = False) -> bool:
    """Read a boolean environment variable (``1``, ``true``, ``yes``, ``on`` are true)."""
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_list(name: str, default: str = "") -> list[str]:
    """Read a comma-separated environment variable as a list of non-empty strings."""
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


def env_secret(name: str) -> str:
    """Read a required secret: a missing or blank value stops the start."""
    value = os.environ[name]
    if not value.strip():
        raise ImproperlyConfigured(f"{name} is empty: set it in the environment.")
    return value


def env_daemon(name: str, default: object) -> str:
    """Read ``DAEMON_<name>``, else the old ``AGENT_<name>`` (before the rename, 2026-11-03)."""
    for key in (f"DAEMON_{name}", f"AGENT_{name}"):
        value = os.getenv(key)
        if value is not None and value != "":
            return value
    return str(default)


BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = env_secret("SECRET_KEY")
DEBUG = env_bool("DEBUG", default=False)
ALLOWED_HOSTS = env_list("ALLOWED_HOSTS")

# Core, or the edition of an installed add-on package (apps/core/edition.py).
EDITION = load_edition()

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    "django_celery_beat",
    "apps.core",
    "apps.accounts",
    "apps.hosts",
    "apps.operations",
    "apps.daemonapi",
    "apps.catalog",
    "apps.labs",
    "apps.gitsync",
    "apps.api",
    "apps.terminals",
    "apps.gateway",
    "apps.seed",
    *EDITION.apps,
]

MIDDLEWARE = [
    "apps.core.middleware.RequestIdMiddleware",
    "apps.core.middleware.DomainErrorMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "apps.core.middleware.StripNulQueryMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.core.middleware.NoStoreForUsersMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.core.context_processors.shell",
                "apps.accounts.sso.sso_words",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# Database: PostgreSQL everywhere, tests included.
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ["DB_NAME"],
        "USER": os.environ["DB_USER"],
        "PASSWORD": os.environ["DB_PASSWORD"],
        "HOST": os.environ["DB_HOST"],
        "PORT": os.environ["DB_PORT"],
        "CONN_MAX_AGE": int(os.getenv("DB_CONN_MAX_AGE", "60")),
        "CONN_HEALTH_CHECKS": True,
    }
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Authentication: custom user, OIDC SSO, ModelBackend as the fallback.
AUTH_USER_MODEL = "accounts.User"
LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "accounts:login"

# OIDC is on when OIDC_RP_CLIENT_ID is set; the client secret is then required. The four endpoints
# come from OIDC_OP_DISCOVERY_ENDPOINT (the discovery document of the provider, as in the other
# Arolo applications) or from the OIDC_OP_*_ENDPOINT variables: see config/oidc.py. Only slot 0
# has a registered callback (development plan 1.1): other slots leave OIDC off and sign in with a
# local account.
OIDC_ENABLED = bool(os.getenv("OIDC_RP_CLIENT_ID"))
AUTHENTICATION_BACKENDS = ["django.contrib.auth.backends.ModelBackend"]
if OIDC_ENABLED:
    AUTHENTICATION_BACKENDS.insert(0, "apps.accounts.backends.OIDCBackend")
    OIDC_RP_CLIENT_ID = os.environ["OIDC_RP_CLIENT_ID"]
    OIDC_RP_CLIENT_SECRET = os.environ["OIDC_RP_CLIENT_SECRET"]
    globals().update(provider_endpoints(os.environ, allow_http=DEBUG))
else:
    # Placeholders so that the library's classes can be built (tests mock the provider).
    OIDC_RP_CLIENT_ID = OIDC_RP_CLIENT_SECRET = ""
    OIDC_OP_AUTHORIZATION_ENDPOINT = OIDC_OP_TOKEN_ENDPOINT = ""
    OIDC_OP_USER_ENDPOINT = OIDC_OP_JWKS_ENDPOINT = ""
# Name of the provider on the sign-in button and in the texts ("Sign in with <name>"); empty
# reads "Sign in with SSO" and "the SSO".
OIDC_PROVIDER_NAME = os.getenv("OIDC_PROVIDER_NAME", "").strip()
OIDC_RP_SIGN_ALGO = os.getenv("OIDC_RP_SIGN_ALGO", "RS256")
OIDC_RP_SCOPES = os.getenv("OIDC_RP_SCOPES", "openid email profile")
OIDC_USE_PKCE = True
OIDC_TIMEOUT = int(os.getenv("OIDC_TIMEOUT", "10"))
LOGIN_REDIRECT_URL_FAILURE = "/login/?sso=failed"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Time zones: UTC in the database, logs and tasks; DISPLAY_TIME_ZONE for the UI.
LANGUAGE_CODE = "en-us"
USE_I18N = False
USE_TZ = True
TIME_ZONE = "UTC"
DISPLAY_TIME_ZONE = os.getenv("DISPLAY_TIME_ZONE", "Europe/Paris")

STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = Path(os.getenv("STATIC_ROOT", BASE_DIR / "staticfiles"))
# A deployed server serves each static file under a name that carries the hash of its content
# (apps/core/staticstorage.py): a browser never runs a page with the files of an older release.
# Not in DEBUG nor in the tests: both read static/ directly, without `collectstatic`.
RUNNING_TESTS = sys.argv[1:2] == ["test"] or os.getenv("NETSTUDIO_TEST_FAST_HASHER") == "1"
STATIC_HASHED = env_bool("STATIC_HASHED", default=not DEBUG) and not RUNNING_TESTS
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": (
            "apps.core.staticstorage.HashedStaticStorage"
            if STATIC_HASHED
            else "django.contrib.staticfiles.storage.StaticFilesStorage"
        )
    },
}
# No media is served. MEDIA_ROOT is only read by the migration that moves the configuration
# files of older versions to NODE_CONFIG_ROOT (below).
MEDIA_ROOT = Path(os.getenv("MEDIA_ROOT", BASE_DIR / "media"))

# Behind Caddy.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
CSRF_TRUSTED_ORIGINS = [
    f"{scheme}://*{host}" if host.startswith(".") else f"{scheme}://{host}"
    for host in ALLOWED_HOSTS
    if host != "*"
    for scheme in ("http", "https")
]

# Daemon. NETSTUDIO_PUBLIC_URL is what the install command points at: required outside
# DEBUG, the dev server of the slot otherwise. The daemon versions drive the "update available"
# notice and the ``error`` status of a host whose daemon is too old.
if DEBUG:
    NETSTUDIO_PUBLIC_URL = os.getenv(
        "NETSTUDIO_PUBLIC_URL", f"http://127.0.0.1:{os.getenv('WEB_PORT', '8000')}"
    )
else:
    NETSTUDIO_PUBLIC_URL = os.environ["NETSTUDIO_PUBLIC_URL"]
# NetStudio is reached under its public URL by definition: its host name is an allowed host and
# its origin a trusted one, so that the settings cannot disagree.
_public = urlsplit(NETSTUDIO_PUBLIC_URL)
if _public.hostname and _public.scheme:
    _host = f"[{_public.hostname}]" if ":" in _public.hostname else _public.hostname
    if _host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_host)
    _origin = f"{_public.scheme}://{_public.netloc.rpartition('@')[2]}"
    if _origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(_origin)
# Path, on the lab hosts, of the root certificate of the private authority that signed the
# server certificate (Caddy's internal one without a public DNS name). Set, with an https://
# public URL, it goes into the install and update commands (curl --cacert, --ca-cert).
DAEMON_CA_CERT = os.getenv("NETSTUDIO_DAEMON_CA_CERT", "").strip()
DAEMON_MIN_VERSION = env_daemon("MIN_VERSION", "0.1.0")
DAEMON_LATEST_VERSION = env_daemon("LATEST_VERSION", DAEMON_MIN_VERSION)
# Update of the daemon from NetStudio: off for a release that changes the
# systemd unit or the config (daemon.sh --upgrade needed); seconds to wait for the report of the
# new daemon before the update fails.
DAEMON_SELF_UPDATE = env_bool("DAEMON_SELF_UPDATE", default=True)
DAEMON_UPGRADE_TIMEOUT = int(os.getenv("DAEMON_UPGRADE_TIMEOUT", "120"))
# Daemon binaries served by /install/netstudio-daemon-<os>-<arch> (/srv/daemon/ in the web
# image; `make daemon-dist` builds them into var/daemon-dist of the clone in DEBUG).
if DEBUG:
    DAEMON_DIST_DIR = Path(env_daemon("DIST_DIR", BASE_DIR / "var" / "daemon-dist"))
else:
    DAEMON_DIST_DIR = Path(env_daemon("DIST_DIR", "/srv/daemon"))
# The pcaps of the packet captures: a storage of their own, never served
# by Caddy (unlike MEDIA_ROOT): only CaptureDownloadView reads them, with the lab access.
if DEBUG:
    CAPTURE_ROOT = Path(os.getenv("CAPTURE_ROOT", BASE_DIR / "var" / "captures"))
else:
    CAPTURE_ROOT = Path(os.getenv("CAPTURE_ROOT", "/srv/captures"))
# The tar files of the saved node configurations: private like the pcaps, never served by the
# front server; only the Configurations views read them, with the lab access.
if DEBUG:
    NODE_CONFIG_ROOT = Path(os.getenv("NODE_CONFIG_ROOT", BASE_DIR / "var" / "node-configs"))
else:
    NODE_CONFIG_ROOT = Path(os.getenv("NODE_CONFIG_ROOT", "/srv/node-configs"))
# Lab gateway: NetStudio writes the Caddy routes of the
# web forwards of the running labs, no access check (decision D-G6). GATEWAY_DOMAIN empty: the
# gateway is off (no file, no gateway name shown). GATEWAY_CONFIG_DIR holds the snippet the
# main Caddyfile imports, a volume shared by caddy and the Celery worker in production (D-G1).
GATEWAY_DOMAIN = os.getenv("GATEWAY_DOMAIN", "").strip().lower().rstrip(".")
if DEBUG:
    GATEWAY_CONFIG_DIR = Path(os.getenv("GATEWAY_CONFIG_DIR", BASE_DIR / "var" / "gateway"))
else:
    GATEWAY_CONFIG_DIR = Path(os.getenv("GATEWAY_CONFIG_DIR", "/srv/gateway"))
# Caddy admin API the worker calls after writing the snippet: reachable on the
# compose network only, never published. Empty: no reload (a dev clone without Caddy). The
# main Caddyfile the worker posts to it (Caddy imports the snippet from its own disk).
GATEWAY_CADDY_ADMIN = os.getenv("GATEWAY_CADDY_ADMIN", "")
GATEWAY_CADDYFILE = Path(os.getenv("GATEWAY_CADDYFILE", "/etc/caddy/Caddyfile"))

# Secrets at rest: Fernet key for registry, Git and license secrets. Keys listed in
# FIELD_ENCRYPTION_OLD_KEYS still decrypt, until `manage.py rotate_encryption_key` has
# re-encrypted every value with FIELD_ENCRYPTION_KEY.
# The dev key of .env.example and the Makefile is public: refused outside DEBUG.
DEV_FIELD_ENCRYPTION_KEY = "AiCkSu5PseZeo9mE48FxItSjwXRDPPs9OvF8tQSIKLk="
FIELD_ENCRYPTION_KEY = env_secret("FIELD_ENCRYPTION_KEY")
if not DEBUG and FIELD_ENCRYPTION_KEY == DEV_FIELD_ENCRYPTION_KEY:
    raise ImproperlyConfigured(
        "FIELD_ENCRYPTION_KEY is the public dev key: generate one for this server."
    )
FIELD_ENCRYPTION_OLD_KEYS = env_list("FIELD_ENCRYPTION_OLD_KEYS")

# Image library: the archive directory (a dedicated volume, required outside
# DEBUG, ``var/image-store`` of the clone in DEBUG), the disk space reserved for it, the skopeo
# binary and the architecture pulled from multi-arch images.
if DEBUG:
    IMAGE_STORE = Path(os.getenv("IMAGE_STORE", BASE_DIR / "var" / "image-store"))
else:
    IMAGE_STORE = Path(os.environ["IMAGE_STORE"])
IMAGE_STORE_QUOTA_GB = int(os.getenv("IMAGE_STORE_QUOTA_GB", "500"))
SKOPEO_BIN = os.getenv("SKOPEO_BIN", "skopeo")
IMAGE_ARCH = os.getenv("IMAGE_ARCH", "amd64")
# Archive downloads by the daemons: behind Caddy, Django answers with
# X-Accel-Redirect and Caddy serves the file. Off by default in DEBUG, where no Caddy runs:
# Django then streams the file itself, with Range support.
IMAGE_ACCEL_REDIRECT = env_bool("IMAGE_ACCEL_REDIRECT", default=not DEBUG)
# Image builds from vrnetlab recipes: time limit of make on the
# build host, free disk asked of the build host (times the size of the vendor file), largest
# vendor file and largest built archive accepted.
IMAGE_BUILD_TIMEOUT_MINUTES = int(os.getenv("IMAGE_BUILD_TIMEOUT_MINUTES", "120"))
IMAGE_BUILD_DISK_FACTOR = int(os.getenv("IMAGE_BUILD_DISK_FACTOR", "3"))
IMAGE_BUILD_MAX_VENDOR_GB = int(os.getenv("IMAGE_BUILD_MAX_VENDOR_GB", "20"))
IMAGE_BUILD_MAX_ARCHIVE_GB = int(os.getenv("IMAGE_BUILD_MAX_ARCHIVE_GB", "30"))

# Git repositories of the labs: working copies (a dedicated volume, required
# outside DEBUG, ``var/git-workdir`` of the clone in DEBUG; unpushed commits live there), the git
# binary and the timeout of one git call. file:// URLs are for local tests only: off
# outside DEBUG unless GIT_ALLOW_FILE_URLS says otherwise.
if DEBUG:
    GIT_WORKDIR = Path(os.getenv("GIT_WORKDIR", BASE_DIR / "var" / "git-workdir"))
else:
    GIT_WORKDIR = Path(os.environ["GIT_WORKDIR"])
GIT_BIN = os.getenv("GIT_BIN", "git")
GIT_TIMEOUT = int(os.getenv("GIT_TIMEOUT", "60"))
GIT_ALLOW_FILE_URLS = env_bool("GIT_ALLOW_FILE_URLS", default=DEBUG)

# Cache (daemon API rate limits). With CACHE_URL (production compose: Redis), the gunicorn
# workers share the counters; without it (dev, tests), each process keeps its own in memory.
CACHE_URL = os.getenv("CACHE_URL", "")
if CACHE_URL:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": CACHE_URL,
            "KEY_PREFIX": "netstudio",
        }
    }
else:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}

# Daemon API rate limits, per minute. A client over a limit gets 429 with Retry-After;
# the daemon retries 429 with backoff. DAEMON_RATE_LIMIT_PER_HOST caps the calls of one enrolled
# daemon (heartbeat, long-poll, job logs every 500 ms per running job...), ENROLL counts
# enrollment attempts per client address, AUTH_FAILURES calls refused with 401 per client
# address and presented host id (a valid credential is never refused). 0 turns a limit off.
# TRUST_X_FORWARDED_FOR: take the client address from the last X-Forwarded-For entry (the one
# Caddy writes); only behind Caddy, where gunicorn is not reachable directly.
DAEMON_RATE_LIMIT_PER_HOST = int(env_daemon("RATE_LIMIT_PER_HOST", "3000"))
DAEMON_RATE_LIMIT_ENROLL = int(env_daemon("RATE_LIMIT_ENROLL", "10"))
DAEMON_RATE_LIMIT_AUTH_FAILURES = int(env_daemon("RATE_LIMIT_AUTH_FAILURES", "30"))
# Largest body of a daemon job result (a config.save result holds every node's
# configuration, base64). Only that endpoint; browser requests keep Django's 2.5 MB default.
DAEMON_RESULT_MAX_BYTES = int(env_daemon("RESULT_MAX_MB", "200")) * 1024 * 1024
TRUST_X_FORWARDED_FOR = env_bool("TRUST_X_FORWARDED_FOR", default=not DEBUG)

# Public API and MCP server, per minute, counted like
# the daemon API limits: API_RATE_LIMIT_PER_TOKEN calls of one personal API token,
# API_RATE_LIMIT_AUTH_FAILURES calls refused with 401 per client address. 0 turns a limit off.
API_RATE_LIMIT_PER_TOKEN = int(os.getenv("API_RATE_LIMIT_PER_TOKEN", "600"))
# All the tokens of one user together (a user holds up to 50 tokens).
API_RATE_LIMIT_PER_USER = int(os.getenv("API_RATE_LIMIT_PER_USER", "1200"))
API_RATE_LIMIT_AUTH_FAILURES = int(os.getenv("API_RATE_LIMIT_AUTH_FAILURES", "30"))
# Long waits in requests hold a gunicorn thread: MCP wait_operation (20 s), the output read of a
# web terminal (15 s) and the terminal poll of a daemon (20 s). At most
# API_WAITS_PER_USER MCP waits of one user, and API_WAITS_TOTAL waits of all three kinds on the
# server at once (default a quarter of workers x threads); over a cap the call answers at once
# with the current state. 0 turns waiting off.
API_WAITS_PER_USER = int(os.getenv("API_WAITS_PER_USER", "2"))
API_WAITS_TOTAL = int(
    os.getenv(
        "API_WAITS_TOTAL",
        str(
            max(
                1,
                int(os.getenv("GUNICORN_WORKERS", "3"))
                * int(os.getenv("GUNICORN_THREADS", "16"))
                // 4,
            )
        ),
    )
)

# Web terminals to the lab nodes. A session ends after
# TERMINAL_IDLE_MINUTES without a keystroke and after TERMINAL_MAX_MINUTES in all; a user has at
# most TERMINAL_PER_USER open, a host TERMINAL_PER_HOST. TERMINAL_OUTPUT_KEPT_KB of output per
# session is kept for the browser (a reload reads it again). The output long-poll of the
# browser holds a gunicorn thread up to 15 s: at most TERMINAL_WAITS_PER_USER of one user, in the
# shared pool API_WAITS_TOTAL; over a cap it answers at once and the page polls every second.
# Browser calls of one user per minute: TERMINAL_RATE_LIMIT_PER_USER; daemon calls of the relay
# per host: DAEMON_RATE_LIMIT_TERMINAL (counted apart from DAEMON_RATE_LIMIT_PER_HOST). 0 turns a
# limit off; TERMINAL_PER_USER=0 turns terminals off.
TERMINAL_IDLE_MINUTES = int(os.getenv("TERMINAL_IDLE_MINUTES", "15"))
TERMINAL_MAX_MINUTES = int(os.getenv("TERMINAL_MAX_MINUTES", "240"))
TERMINAL_PER_USER = int(os.getenv("TERMINAL_PER_USER", "4"))
TERMINAL_PER_HOST = int(os.getenv("TERMINAL_PER_HOST", "16"))
TERMINAL_OUTPUT_KEPT_KB = int(os.getenv("TERMINAL_OUTPUT_KEPT_KB", "256"))
TERMINAL_WAITS_PER_USER = int(os.getenv("TERMINAL_WAITS_PER_USER", "4"))
# Ended sessions are deleted after TERMINAL_RETENTION_DAYS; their operation stays (the audit).
TERMINAL_RETENTION_DAYS = int(os.getenv("TERMINAL_RETENTION_DAYS", "30"))
TERMINAL_RATE_LIMIT_PER_USER = int(os.getenv("TERMINAL_RATE_LIMIT_PER_USER", "3000"))
DAEMON_RATE_LIMIT_TERMINAL = int(env_daemon("RATE_LIMIT_TERMINAL", "6000"))

# Packet captures on a link end: a capture runs at most
# CAPTURE_MAX_MINUTES (at most 30) and CAPTURE_MAX_MB; a user runs CAPTURE_PER_USER at once, a
# host CAPTURE_PER_HOST; the pcaps are kept CAPTURE_KEEP_DAYS. CAPTURE_PER_USER=0 turns
# captures off.
# CAPTURE_PER_HOST=0 lifts the host limit. The others are bounded: at least 1 minute, 1 MB,
# 1 day.
CAPTURE_MAX_MINUTES = min(max(int(os.getenv("CAPTURE_MAX_MINUTES", "10")), 1), 30)
CAPTURE_MAX_MB = max(int(os.getenv("CAPTURE_MAX_MB", "100")), 1)
CAPTURE_PER_USER = max(int(os.getenv("CAPTURE_PER_USER", "2")), 0)
CAPTURE_PER_HOST = max(int(os.getenv("CAPTURE_PER_HOST", "4")), 0)
CAPTURE_KEEP_DAYS = max(int(os.getenv("CAPTURE_KEEP_DAYS", "7")), 1)

# Tests: Django's runner with the rate limits off (apps/core/testrunner.py).
TEST_RUNNER = "apps.core.testrunner.TestRunner"
# Set by that runner only: a fast hasher for the users the tests make (never in a server).
if os.getenv("NETSTUDIO_TEST_FAST_HASHER") == "1":
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# Celery: Redis broker, tasks discovered in each app.
CELERY_BROKER_URL = os.environ["CELERY_BROKER_URL"]
CELERY_TIMEZONE = "UTC"
CELERY_TASK_TRACK_STARTED = True
# Periodic tasks: stored by django-celery-beat. The entries below are written to its
# tables when beat starts, so the code stays the reference for their schedule (config/beat.py).
CELERY_BEAT_SCHEDULER = "config.beat:DatabaseScheduler"
CELERY_BEAT_SCHEDULE = {
    # Host liveness and job expiry every 30 s.
    "check-host-liveness": {"task": "apps.hosts.tasks.check_host_liveness", "schedule": 30.0},
    # Daemon updates: queue the asked ones once the host is idle, fail the late ones.
    "sweep-daemon-upgrades": {
        "task": "apps.operations.tasks.sweep_daemon_upgrades",
        "schedule": 30.0,
    },
    # Web terminals nobody polls: idle, too long, browser or daemon gone, every 30 s.
    "sweep-terminals": {"task": "apps.terminals.tasks.sweep_terminals", "schedule": 30.0},
    # Host checks older than 30 days, once a day.
    "purge-host-checks": {
        "task": "apps.hosts.tasks.purge_host_checks",
        "schedule": crontab(hour=3, minute=17),
    },
    # Moved tags of the registry images, once a day.
    "check-image-updates": {
        "task": "apps.images.tasks.check_image_updates_all",
        "schedule": crontab(hour=4, minute=7),
    },
    # Uploads receiving with no chunk for 24 h, every hour.
    "purge-abandoned-uploads": {
        "task": "apps.images.tasks.purge_abandoned_uploads",
        "schedule": crontab(minute=23),
    },
    # Image builds a lost task left preparing or finishing, every 5 min.
    "sweep-builds": {"task": "apps.images.tasks.sweep_builds", "schedule": 300.0},
    # Pulls whose worker died, and uploads a lost task left verifying, every 5 min.
    "sweep-pulls-and-uploads": {
        "task": "apps.images.tasks.sweep_pulls_and_uploads",
        "schedule": 300.0,
    },
    # Starts and Apply now whose image check task was lost, every 5 min.
    "sweep-lost-operations": {
        "task": "apps.operations.tasks.sweep_lost_operations",
        "schedule": 300.0,
    },
    # New commits in the repositories linked to labs, every 10 min.
    "fetch-git-remotes": {"task": "apps.gitsync.tasks.fetch_git_remotes", "schedule": 600.0},
    # Git operations whose task was lost, every 5 min.
    "sweep-git-operations": {"task": "apps.gitsync.tasks.sweep_git_operations", "schedule": 300.0},
    # Resource samples: 5-minute averages after 24 h, purge after 7 days, hourly.
    "compact-samples": {
        "task": "apps.metrics.tasks.compact_samples",
        "schedule": crontab(minute=11),
    },
    # Gateway routes rewritten every 10 min, repairs a change no trigger saw.
    "sync-gateway": {"task": "apps.gateway.tasks.sync_gateway", "schedule": 600.0},
    # Saved node configurations beyond the last 20 per node, unpinned, nightly.
    "prune-node-configs": {
        "task": "apps.labs.tasks.prune_node_configs",
        "schedule": crontab(hour=2, minute=43),
    },
}

# Logging to stdout, never print(). Every handler masks secrets:
# apps.core.logfilters.SecretsFilter, and writes the id of the request (RequestIdMiddleware) or
# Celery task. django.server (runserver request lines) goes through the same handler; the
# Celery worker keeps this configuration (config/celery.py).
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "secrets": {"()": "apps.core.logfilters.SecretsFilter"},
        "request_id": {"()": "apps.core.logfilters.RequestIdFilter"},
        "client_errors": {"()": "apps.core.logfilters.ClientErrorFilter"},
    },
    "formatters": {
        # request_id: the request or Celery task the line comes from, "-" otherwise.
        "plain": {"format": "%(asctime)s %(levelname)s [%(request_id)s] %(name)s %(message)s"},
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "plain",
            "filters": ["secrets", "request_id"],
        },
    },
    "root": {"handlers": ["console"], "level": LOG_LEVEL},
    "loggers": {
        "django": {"handlers": ["console"], "level": LOG_LEVEL, "propagate": False},
        "django.server": {"handlers": ["console"], "level": LOG_LEVEL, "propagate": False},
        # billiard's process logger (Celery's embedded beat, -B): without a handler here, the
        # child adds its own, in Celery's format and without the secrets filter.
        "multiprocessing": {"handlers": ["console"], "level": LOG_LEVEL, "propagate": False},
        # One line per refused request (403, 404), no traceback.
        "django.request": {
            "handlers": ["console"],
            "level": LOG_LEVEL,
            "propagate": False,
            "filters": ["client_errors"],
        },
    },
}

# Last: the settings of the edition, added to those above.
apply_settings(EDITION, globals(), os.environ)
