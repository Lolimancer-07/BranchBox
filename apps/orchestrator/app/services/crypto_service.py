from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re

from cryptography.fernet import Fernet, InvalidToken

_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class CryptoConfigurationError(ValueError):
    """Raised when encryption key configuration is missing or invalid."""


class CryptoDecryptionError(ValueError):
    """Raised when encrypted payload verification or decryption fails."""


def normalize_fernet_key(raw_key: str) -> bytes:
    """Validate and normalize a 32-byte hex or URL-safe base64 Fernet key."""
    candidate = (raw_key or "").strip()
    if not candidate:
        raise CryptoConfigurationError("BRANCHBOX_ENCRYPTION_KEY cannot be empty.")
    if candidate.startswith("CHANGE_ME_"):
        raise CryptoConfigurationError("BRANCHBOX_ENCRYPTION_KEY still contains a CHANGE_ME_ placeholder.")

    if _HEX_64_RE.fullmatch(candidate):
        raw_bytes = bytes.fromhex(candidate)
        key_bytes = base64.urlsafe_b64encode(raw_bytes)
    else:
        try:
            decoded = base64.urlsafe_b64decode(candidate.encode("ascii"))
        except (ValueError, UnicodeEncodeError, binascii.Error) as exc:
            raise CryptoConfigurationError(
                "BRANCHBOX_ENCRYPTION_KEY must be a 64-character hex string or 32-byte URL-safe base64 Fernet key."
            ) from exc
        if len(decoded) != 32:
            raise CryptoConfigurationError(
                "BRANCHBOX_ENCRYPTION_KEY must decode to exactly 32 bytes."
            )
        key_bytes = base64.urlsafe_b64encode(decoded)

    # Validate directly with Fernet to ensure exact format acceptance.
    Fernet(key_bytes)
    return key_bytes


def derive_dev_fernet_key(auth_secret: str) -> bytes:
    """Derive a deterministic Fernet key for local HTTP development/tests."""
    secret_bytes = (auth_secret or "branchbox-ephemeral-dev-secret").encode("utf-8")
    digest = hmac.new(secret_bytes, b"branchbox:encryption:v1", hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest)


class CryptoService:
    """Authenticated symmetric encryption for OAuth tokens and project secrets."""

    def __init__(
        self,
        *,
        encryption_key: str = "",
        fallback_secret: str = "",
        require_explicit_key: bool = False,
    ) -> None:
        self.require_explicit_key = require_explicit_key
        cleaned = (encryption_key or "").strip()
        self.has_explicit_key = bool(cleaned)
        if cleaned:
            key_bytes = normalize_fernet_key(cleaned)
        elif require_explicit_key:
            key_bytes = b""
        else:
            key_bytes = derive_dev_fernet_key(fallback_secret)
        self._fernet = Fernet(key_bytes) if key_bytes else None

    def validate_prod_configuration(self) -> None:
        """Fail closed at startup in HTTPS production when BRANCHBOX_ENCRYPTION_KEY is absent."""
        if self.require_explicit_key and (not self.has_explicit_key or self._fernet is None):
            raise CryptoConfigurationError(
                "BRANCHBOX_ENCRYPTION_KEY is required when PUBLIC_SCHEME=https."
            )

    def _require_cipher(self) -> Fernet:
        if self._fernet is None:
            raise CryptoConfigurationError(
                "Encryption key is not configured; set BRANCHBOX_ENCRYPTION_KEY."
            )
        return self._fernet

    def encrypt(self, plaintext: str) -> str:
        if not isinstance(plaintext, str):
            raise TypeError("Plaintext must be a string.")
        cipher = self._require_cipher()
        return cipher.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, ciphertext: str) -> str:
        if not ciphertext or not isinstance(ciphertext, str):
            raise CryptoDecryptionError("Ciphertext cannot be empty.")
        cipher = self._require_cipher()
        try:
            raw = cipher.decrypt(ciphertext.encode("ascii"))
        except (InvalidToken, UnicodeEncodeError, ValueError) as exc:
            raise CryptoDecryptionError("Failed to verify or decrypt encrypted payload.") from exc
        return raw.decode("utf-8")
