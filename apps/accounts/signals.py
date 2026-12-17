"""Signals of the accounts app."""

from django.dispatch import Signal


class SignInRefused(Exception):
    """A receiver of ``provider_sign_in`` refuses the sign-in; the message says why, for the log."""


#: An OpenID Connect sign-in is accepted. Sent with ``user`` (saved), ``claims`` and ``created``;
#: sent inside the transaction that creates the account when ``created`` is true. A receiver may
#: raise ``SignInRefused``.
provider_sign_in = Signal()
