"""OIDC authentication backend.

Users are matched on the OIDC subject (``oidc_sub``) first, then on their email. The email
match only links accounts that have no subject yet (a local account signing in through the
SSO for the first time); an account already linked to another subject is never taken over.
"""

import logging

from django.db import transaction
from mozilla_django_oidc.auth import OIDCAuthenticationBackend

from apps.accounts.models import User
from apps.accounts.roles import DEFAULT_ROLE
from apps.accounts.services import set_role
from apps.accounts.signals import SignInRefused, provider_sign_in
from apps.core import events

logger = logging.getLogger(__name__)


class OIDCBackend(OIDCAuthenticationBackend):
    """mozilla-django-oidc backend with NetStudio's user matching and default role."""

    def authenticate(self, request, **kwargs):
        """Authenticate through the provider; refuse inactive accounts."""
        try:
            user = super().authenticate(request, **kwargs)
        except SignInRefused as refused:
            logger.warning("SSO sign-in refused: %s", refused)
            return None
        if user is not None and not user.is_active:
            logger.warning("SSO sign-in refused for inactive user %s", user.pk)
            return None
        return user

    def get_user(self, user_id):
        """Return the user of a session, or None once it is deactivated (as ``ModelBackend``)."""
        user = super().get_user(user_id)
        return user if user is not None and user.is_active else None

    def verify_claims(self, claims: dict) -> bool:
        """Require a subject; require an email when the email scope is requested."""
        if not claims.get("sub"):
            return False
        return super().verify_claims(claims)

    def filter_users_by_claims(self, claims: dict):
        """Return the users matching ``sub``, or else the unlinked users matching ``email``."""
        sub = claims.get("sub")
        if sub:
            by_sub = User.objects.filter(oidc_sub=sub)
            if by_sub.exists():
                return by_sub
        email = claims.get("email")
        if not email:
            return User.objects.none()
        return User.objects.filter(email__iexact=email, oidc_sub__isnull=True)

    def create_user(self, claims: dict) -> User:
        """Create the account at the first SSO sign-in, with the default role."""
        with transaction.atomic():
            user = User.objects.create_user(
                self._free_username(claims),
                email=claims.get("email", ""),
                first_name=claims.get("given_name", ""),
                last_name=claims.get("family_name", ""),
            )
            user.oidc_sub = claims["sub"]
            user.set_unusable_password()
            user.save()
            with events.signing_in(user):
                set_role(user, DEFAULT_ROLE)
                events.record("user.created", f"User {user.get_username()}")
                provider_sign_in.send(sender=type(self), user=user, claims=claims, created=True)
        logger.info("User %s created at its first SSO sign-in", user.pk)
        return user

    def update_user(self, user: User, claims: dict) -> User:
        """Link the account to the subject and refresh the name and email from the SSO."""
        if user.oidc_sub is None:
            user.oidc_sub = claims["sub"]
            logger.info("User %s linked to its SSO account", user.pk)
        user.email = claims.get("email", user.email)
        user.first_name = claims.get("given_name", user.first_name)
        user.last_name = claims.get("family_name", user.last_name)
        user.save()
        with events.signing_in(user):
            provider_sign_in.send(sender=type(self), user=user, claims=claims, created=False)
        return user

    @staticmethod
    def _free_username(claims: dict) -> str:
        """Pick ``preferred_username``, else the email, else a name built from the subject."""
        max_length = User._meta.get_field("username").max_length
        for candidate in (claims.get("preferred_username"), claims.get("email")):
            if (
                candidate
                and len(candidate) <= max_length
                and not User.objects.filter(username__iexact=candidate).exists()
            ):
                return candidate
        return f"sso-{claims['sub']}"[:max_length]
