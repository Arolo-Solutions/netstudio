"""Who may use which host and which template. Core sets no limit; an edition names functions that
do (``Edition.denied_hosts``, ``Edition.denied_templates``).

A limit acts on what is added: a new, imported, duplicated or moved lab, a node added to a lab. What
is already in a lab keeps working.
"""

from collections.abc import Collection

from django.conf import settings

from apps.core.edition import call


def denied_hosts(user) -> Collection[int]:
    """Return the ids of the hosts ``user`` cannot put a lab on. ``user`` None: no limit."""
    return () if user is None else call(settings.EDITION.denied_hosts, user, default=())


def denied_templates(user) -> Collection[int]:
    """Return the ids of the templates ``user`` cannot add to a lab. ``user`` None: no limit."""
    return () if user is None else call(settings.EDITION.denied_templates, user, default=())
