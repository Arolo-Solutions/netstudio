"""``GET /me``: who the token acts as."""

from apps.api.services import serialize
from apps.api.services.access import Caller


def me(caller: Caller) -> dict:
    """Return the user of the token, their role and the token itself (never its value)."""
    user = caller.user
    return {
        "user": {**serialize.user_ref(user), "email": user.email},
        "role": caller.role,
        "token": serialize.token_row(caller.token),
    }
