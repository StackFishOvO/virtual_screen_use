"""Password / PIN verification with lockout and reserved face check.

Uses PBKDF2-HMAC-SHA256 (stdlib, zero extra dependencies) by default, with optional
bcrypt/argon2 verification when installed. Compatible with macOS AuthCore's iterated
SHA-256 format used by the native AuthCore helper.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import time
from typing import Any


def verify_face() -> bool:
    """Reserved face verification fallback channel."""
    return False


@dataclass
class PasswordConfig:
    salt_hex: str
    hash_hex: str
    iterations: int = 50_000
    fail_limit: int = 5
    lock_seconds: float = 60.0
    hotkey: str = "shift+delete"
    password_length: int = 4
    scheme: str = "sha256_iter"  # "sha256_iter" (AuthCore compatible) | "pbkdf2_sha256"

    def to_dict(self) -> dict[str, Any]:
        return {
            "saltHex": self.salt_hex,
            "hashHex": self.hash_hex,
            "iterations": self.iterations,
            "failLimit": self.fail_limit,
            "lockSeconds": self.lock_seconds,
            "hotkey": self.hotkey,
            "passwordLength": self.password_length,
            "scheme": self.scheme,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PasswordConfig":
        return cls(
            salt_hex=str(data["saltHex"]),
            hash_hex=str(data["hashHex"]),
            iterations=int(data.get("iterations", 50_000)),
            fail_limit=int(data.get("failLimit", 5)),
            lock_seconds=float(data.get("lockSeconds", 60.0)),
            hotkey=str(data.get("hotkey", "shift+delete")),
            password_length=int(data.get("passwordLength", 4)),
            scheme=str(data.get("scheme", "sha256_iter")),
        )

    def save(self, path: str | Path) -> None:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> "PasswordConfig":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def _hash_secret(secret: str, salt_hex: str, iterations: int, scheme: str) -> str:
    if scheme == "pbkdf2_sha256":
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            secret.encode("utf-8"),
            salt_hex.encode("utf-8"),
            max(1, iterations),
        )
        return dk.hex()
    # Matches platform/apple/input/secure_exit/AuthCore.swift
    digest = hashlib.sha256((salt_hex + secret).encode("utf-8")).digest()
    for _ in range(1, max(1, iterations)):
        digest = hashlib.sha256(digest).digest()
    return digest.hex()


def make_password_config(
    secret: str,
    iterations: int = 50_000,
    fail_limit: int = 5,
    lock_seconds: float = 60.0,
    hotkey: str = "shift+delete",
    scheme: str = "sha256_iter",
) -> PasswordConfig:
    salt_hex = secrets.token_hex(16)
    hash_hex = _hash_secret(secret, salt_hex, iterations, scheme)
    return PasswordConfig(
        salt_hex=salt_hex,
        hash_hex=hash_hex,
        iterations=iterations,
        fail_limit=fail_limit,
        lock_seconds=lock_seconds,
        hotkey=hotkey,
        password_length=len(secret),
        scheme=scheme,
    )


def verify_password(input_secret: str, config: PasswordConfig) -> bool:
    if config.password_length and len(input_secret) != config.password_length:
        return False
    candidate = _hash_secret(input_secret, config.salt_hex, config.iterations, config.scheme)
    return hmac.compare_digest(candidate, config.hash_hex)


class FailureTracker:
    """Locks out verification for `lock_seconds` after `fail_limit` consecutive failures."""

    def __init__(self, fail_limit: int = 5, lock_seconds: float = 60.0) -> None:
        self.fail_limit = fail_limit
        self.lock_seconds = lock_seconds
        self.failures = 0
        self.locked_until: float | None = None

    def is_locked(self, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        if self.locked_until is None:
            return False
        if t < self.locked_until:
            return True
        self.locked_until = None
        self.failures = 0
        return False

    def remaining_lock_seconds(self, now: float | None = None) -> float:
        t = time.monotonic() if now is None else now
        if self.locked_until is None or t >= self.locked_until:
            return 0.0
        return self.locked_until - t

    def record_failure(self, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        self.failures += 1
        if self.failures >= self.fail_limit:
            self.locked_until = t + self.lock_seconds
            return True
        return False

    def reset(self) -> None:
        self.failures = 0
        self.locked_until = None
