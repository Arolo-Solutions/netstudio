"""The three roles (administrator, lab user, viewer), carried by Django groups of the same name."""

from django.db import models


class Role(models.TextChoices):
    """A user's role. The value is the name of the role group."""

    ADMINISTRATOR = "administrator", "Administrator"
    LAB_USER = "lab_user", "Lab user"
    VIEWER = "viewer", "Viewer"


#: Role given to an account created at its first SSO sign-in.
DEFAULT_ROLE = Role.LAB_USER
