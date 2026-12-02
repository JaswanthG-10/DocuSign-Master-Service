"""Fernet-based symmetric encryption utility for sensitive blobs at rest."""

from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet


class Encrypter:
    """Symmetric Fernet encrypter for protecting sensitive config blobs at rest."""

    def __init__(self, key: str | bytes | None = None) -> None:
        """Initialize Encrypter with a Fernet key or arbitrary passphrase (derived via SHA-256)."""
        if key is None or (isinstance(key, str) and not key.strip()):
            self._key = Fernet.generate_key()
        else:
            raw = key.encode("utf-8") if isinstance(key, str) else key
            try:
                Fernet(raw)
                self._key = raw
            except Exception:
                # Derive a valid 32-byte urlsafe base64 Fernet key from arbitrary secret material.
                digest = hashlib.sha256(raw).digest()
                self._key = base64.urlsafe_b64encode(digest)
        self._fernet = Fernet(self._key)

    @staticmethod
    def generate_key() -> str:
        """Generate a new URL-safe base64-encoded 32-byte Fernet key."""
        return Fernet.generate_key().decode("ascii")

    def encrypt(self, plaintext: str) -> str:
        """Encrypt UTF-8 plaintext string and return base64 ciphertext string."""
        token = self._fernet.encrypt(plaintext.encode("utf-8"))
        return token.decode("ascii")

    def decrypt(self, ciphertext: str) -> str:
        """Decrypt base64 ciphertext string and return UTF-8 plaintext string."""
        plaintext = self._fernet.decrypt(ciphertext.encode("ascii"))
        return plaintext.decode("utf-8")
