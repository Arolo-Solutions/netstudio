"""Local accounts, managed by administrators in the Users tab: create, set a password,
deactivate and reactivate.

An account from the SSO (it has an OIDC subject) keeps an unusable password: the SSO checks
who signs in. A deactivated account cannot sign in, its sessions end and its API tokens stop
working (``apps.api.services.tokens``); its labs, shares and tokens are kept, and an
administrator still sees and acts on its labs.
"""

import logging

from django.db import transaction
from django.db.models import Q, QuerySet

from apps.accounts.models import User
from apps.accounts.roles import Role
from apps.accounts.services.roles import set_role
from apps.accounts.services.teams import TeamChangeRefused
from apps.accounts.sso import external_source, sso_source
from apps.core import events

logger = logging.getLogger(__name__)


def active_administrators() -> QuerySet[User]:
    """Return the active accounts that are administrators (role group or superuser)."""
    return (
        User.objects.filter(is_active=True)
        .filter(Q(is_superuser=True) | Q(groups__name=Role.ADMINISTRATOR))
        .distinct()
    )


def is_last_active_administrator(user: User) -> bool:
    """Return True when ``user`` is the only active administrator left."""
    admins = active_administrators()
    return admins.filter(pk=user.pk).exists() and not admins.exclude(pk=user.pk).exists()


def is_sso_account(user: User) -> bool:
    """Return True for an account that signs in elsewhere: its password stays there.

    It is linked to the OpenID Connect provider, or an edition brought it
    (``Edition.sign_in_source``), with no password of its own.
    """
    return bool(user.oidc_sub or (not user.has_usable_password() and external_source()))


def create_local_user(actor: User, form) -> User:
    """Create the account of a valid ``UserCreateForm`` with its role, as ``actor``."""
    with transaction.atomic():
        user = form.save()
        set_role(user, form.cleaned_data["role"])
        role = Role(form.cleaned_data["role"]).label
        events.record(
            "user.created",
            f"User {user.get_username()}",
            user=actor,
            changes=[("Role", "", role)],
        )
    logger.info("User %s created local user %s", actor.pk, user.pk)
    return user


def reset_password(actor: User, user: User, form) -> None:
    """Save the new password of a valid ``UserPasswordForm``; refused for an SSO account."""
    if is_sso_account(user):
        raise TeamChangeRefused(
            f"This account signs in through {sso_source()}: its password is managed there."
        )
    form.save()
    events.record("user.password_set", f"User {user.get_username()}", user=actor)
    logger.info("User %s set a new password for user %s", actor.pk, user.pk)


def set_active(actor: User, user: User, active: bool) -> None:
    """Deactivate or reactivate ``user``, as the administrator ``actor``.

    Nothing is deleted: the labs, shares and API tokens of the account stay. An administrator
    cannot deactivate their own account, nor the last active administrator.
    """
    if not active:
        if actor.pk == user.pk:
            raise TeamChangeRefused(
                "You cannot deactivate your own account. Ask another administrator."
            )
        if is_last_active_administrator(user):
            raise TeamChangeRefused(
                "This is the last active administrator: make another administrator first."
            )
    if active and user.is_active:
        return
    # Saved even when inactive already: an edition that suspended the account hears of it.
    user.is_active = active
    changes = events.saved_changes(user, ["is_active"])
    user.save(update_fields=["is_active", "updated_at"])
    if changes:
        code = "user.reactivated" if active else "user.deactivated"
        events.record(code, f"User {user.get_username()}", user=actor)
    logger.info("User %s %s user %s", actor.pk, "reactivated" if active else "deactivated", user.pk)
