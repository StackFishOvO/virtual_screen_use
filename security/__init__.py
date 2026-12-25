"""Security layer: machine fingerprint binding and password verification."""

from .fingerprint import (
    FingerprintResult,
    collect_fingerprint,
    verify_against_baseline,
    verify_baseline_file,
    save_baseline,
    load_baseline,
)
from .password import (
    PasswordConfig,
    FailureTracker,
    make_password_config,
    verify_password,
    verify_face,
)

__all__ = [
    "FingerprintResult",
    "collect_fingerprint",
    "verify_against_baseline",
    "verify_baseline_file",
    "save_baseline",
    "load_baseline",
    "PasswordConfig",
    "FailureTracker",
    "make_password_config",
    "verify_password",
    "verify_face",
]
