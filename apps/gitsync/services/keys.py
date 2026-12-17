"""SSH keys of the labs and of the Git servers.

The key pair of a lab is ed25519, generated with ``cryptography`` in OpenSSH format: the
public key is stored in clear and shown, the private key is stored encrypted and never leaves
NetStudio.
"""

import base64
import hashlib

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from apps.gitsync.models import GitRemote


def new_key_pair(comment: str) -> tuple[str, str]:
    """Return ``(private OpenSSH PEM, public OpenSSH line)`` of a new ed25519 key."""
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode()
    public = key.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    return private, f"{public.decode()} {comment}"


def key_comment(remote: GitRemote) -> str:
    """Return the comment of the public key: ``netstudio-<lab name>``."""
    return f"netstudio-{remote.lab.name}"


def generate_ssh_key(remote: GitRemote) -> str:
    """Give ``remote`` a new key pair (replacing any previous one) and return the public key.

    The previous deploy key stops working: write access is unknown until the next test.
    """
    private, public = new_key_pair(key_comment(remote))
    remote.set_secret(private)
    remote.ssh_public_key = public
    remote.can_push = None
    remote.last_test_at = None
    remote.save(
        update_fields=[
            "secret_encrypted",
            "ssh_public_key",
            "can_push",
            "last_test_at",
            "updated_at",
        ]
    )
    return public


def fingerprint(line: str) -> tuple[str, str]:
    """Return ``(SHA256:..., TYPE)`` of a known_hosts or public key line, or ``("", "")``.

    ``[host]:port ssh-ed25519 AAAA...`` and ``ssh-ed25519 AAAA... comment`` both work.
    """
    fields = line.split()
    for index, field in enumerate(fields[:-1]):
        if field.startswith(("ssh-", "ecdsa-", "sk-")):
            try:
                blob = base64.b64decode(fields[index + 1], validate=True)
            except ValueError:
                return "", ""
            digest = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
            kind = field.removeprefix("ssh-").split("-")[0].upper()
            return f"SHA256:{digest}", kind
    return "", ""


#: Order in which the key of a server is shown, when it has several.
_PREFERRED = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ssh-rsa")


def host_fingerprint(host_key: str) -> tuple[str, str]:
    """Return the fingerprint and type of the preferred key among the known_hosts lines."""
    lines = [line for line in host_key.splitlines() if line.strip() and not line.startswith("#")]
    for kind in _PREFERRED:
        for line in lines:
            if f" {kind} " in f" {line} ":
                return fingerprint(line)
    return fingerprint(lines[0]) if lines else ("", "")
