"""HMAC signatures for verifying incoming webhooks and signing outgoing requests."""
from __future__ import annotations

import base64
import hashlib
import hmac
from dataclasses import dataclass

ALGORITHMS = ("sha1", "sha256", "sha384", "sha512")
ENCODINGS = ("hex", "base64")


@dataclass(frozen=True)
class Signing:
    secret: str
    header: str
    algorithm: str = "sha256"
    prefix: str = "sha256="
    encoding: str = "hex"


def compute_signature(signing: Signing, body: bytes) -> str:
    """Return the signature header value: prefix + HMAC(secret, body)."""
    digest = hmac.new(
        signing.secret.encode("utf-8"), body, getattr(hashlib, signing.algorithm)
    ).digest()
    encoded = digest.hex() if signing.encoding == "hex" else base64.b64encode(digest).decode()
    return signing.prefix + encoded


def verify_signature(signing: Signing, body: bytes, received: str | None) -> bool:
    if not received:
        return False
    expected = compute_signature(signing, body)
    return hmac.compare_digest(received.strip().encode(errors="surrogateescape"), expected.encode())
