"""An instance of a stack in a lab.

Dropping a stack in the studio creates one ``LabStack`` (``collector1``) and one ``Node`` per
member of the stack (``Node.stack``, ``Node.stack_member``). The secrets of the instance
(database passwords) are generated when it is created and kept encrypted: never
shown, never exported, never sent to Git; a start resolves ``${secret:<name>}`` with them.

Deleting the instance deletes its members (CASCADE); the stack itself cannot be deleted while
an instance uses it (PROTECT, as a template).
"""

import json
import secrets as secrets_module

from django.db import models

from apps.core import crypto

#: Length of a generated secret: 24 URL-safe characters.
SECRET_LENGTH = 24
_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def generate_secret() -> str:
    """Return a new random secret of ``SECRET_LENGTH`` URL-safe characters."""
    return "".join(secrets_module.choice(_ALPHABET) for _ in range(SECRET_LENGTH))


class LabStack(models.Model):
    """One stack instance of a lab: its name and its encrypted secrets."""

    lab = models.ForeignKey("labs.Lab", on_delete=models.CASCADE, related_name="stacks")
    stack = models.ForeignKey(
        "catalog.Stack",
        on_delete=models.PROTECT,
        related_name="instances",
        help_text="A stack used by a lab cannot be deleted, only disabled.",
    )
    name = models.CharField(
        max_length=30, help_text="Instance name, unique in the lab: the web member's node name."
    )
    # Snapshot of the stack definition taken when the instance is created: the
    # rules of the instance follow it, so an edit of the stack changes new instances only.
    web = models.CharField(
        max_length=30, blank=True, help_text="Web member of the definition at creation."
    )
    secret_names = models.JSONField(
        default=list, blank=True, help_text="Secret names of the definition at creation."
    )
    definition_members = models.JSONField(
        default=list,
        blank=True,
        help_text="Parsed members of the definition at creation (catalog.Stack.members).",
    )
    secrets_encrypted = models.TextField(
        blank=True, help_text="JSON {name: value} of the generated secrets, encrypted."
    )
    provision_state_encrypted = models.TextField(
        blank=True,
        help_text="JSON of what the provisioning keeps (the netstudio account password, the"
        " token, ids), encrypted. The token is never shown nor exported.",
    )
    provision_settings = models.JSONField(
        default=dict,
        blank=True,
        help_text="Values the user gave to the settings the stack declares, by name; a setting"
        " without a value takes its default (Stack.settings).",
    )
    login_username = models.CharField(
        max_length=100,
        blank=True,
        help_text="Login of the tool for this instance; empty: the login of the stack (shown"
        " only).",
    )
    login_password_encrypted = models.TextField(
        blank=True, help_text="Password of the login of this instance, encrypted."
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "lab_stacks"
        verbose_name = "stack instance"
        verbose_name_plural = "stack instances"
        ordering = ["lab", "name"]
        constraints = [
            models.UniqueConstraint(fields=["lab", "name"], name="labs_labstack_name_unique"),
        ]

    def __str__(self) -> str:
        """Return ``lab/instance``."""
        return f"{self.lab}/{self.name}"

    @property
    def login_password(self) -> str:
        """The password of the login of this instance (shown to users like the stack login)."""
        return crypto.decrypt(self.login_password_encrypted)

    @login_password.setter
    def login_password(self, value: str) -> None:
        """Store the password of the login of this instance encrypted."""
        self.login_password_encrypted = crypto.encrypt(value) if value else ""

    @property
    def login_hint(self) -> str:
        """The login shown to users: the one of this instance, else the login of the stack."""
        if self.login_username:
            password = self.login_password
            return f"{self.login_username} / {password}" if password else self.login_username
        return self.stack.login_hint

    @property
    def login_parts(self) -> tuple[str, str]:
        """``(username, password)`` of the login shown to users, split so the password copies."""
        if self.login_username:
            return self.login_username, self.login_password
        login = self.stack.login or {}
        return login.get("username", ""), login.get("password", "")

    def get_secrets(self) -> dict[str, str]:
        """Return the decrypted secrets, for a start only (never rendered, never logged)."""
        text = crypto.decrypt(self.secrets_encrypted)
        return json.loads(text) if text else {}

    def set_secrets(self, values: dict[str, str]) -> None:
        """Store ``values`` encrypted (an empty map clears them)."""
        self.secrets_encrypted = (
            crypto.encrypt(json.dumps(values, sort_keys=True)) if values else ""
        )

    def get_provision_state(self) -> dict[str, str]:
        """Return the kept values of the provisioning, decrypted (never rendered whole)."""
        text = crypto.decrypt(self.provision_state_encrypted)
        return json.loads(text) if text else {}

    def set_provision_state(self, values: dict[str, str]) -> None:
        """Store the kept values of the provisioning encrypted (an empty map clears them)."""
        self.provision_state_encrypted = (
            crypto.encrypt(json.dumps(values, sort_keys=True)) if values else ""
        )

    def fill_secrets(self, names: list[str]) -> None:
        """Generate the secrets of ``names`` the instance does not have yet; keep the others."""
        values = self.get_secrets()
        for name in names:
            if name not in values:
                values[name] = generate_secret()
        self.set_secrets(values)

    def take_snapshot(self, stack) -> None:
        """Copy what the instance rules need from ``stack`` (creation, or a copy of a lab)."""
        self.web = stack.web
        self.secret_names = list(stack.secrets)
        self.definition_members = [dict(member) for member in stack.members]

    @property
    def member_keys(self) -> list[str]:
        """The member names of the snapshot, in the order of the definition."""
        return [member["key"] for member in self.definition_members]

    def member(self, key: str) -> dict | None:
        """Return the snapshot member ``key``, or None."""
        return next((m for m in self.definition_members if m["key"] == key), None)

    def member_node_name(self, member: str) -> str:
        """Return the node name of ``member``: the instance name for the web member."""
        return node_name(self.name, member, self.web)


def node_name(instance: str, member: str, web: str) -> str:
    """Return the node name of ``member`` of ``instance``: ``collector1``, ``collector1-db``."""
    return instance if member == web else f"{instance}-{member}"
