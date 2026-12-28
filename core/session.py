"""Token authentication and role-based method whitelists."""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path
import secrets
from typing import Literal

Role = Literal["gui", "mcp", "script"]

# Method visibility per role:
# - GUI: full access
# - MCP: excludes input.intercept_*, security.*, display.create, display.set_primary, recording.mode, rag.register_token
# - Script: restricted to configured whitelist (default excludes security.*, input.intercept_*, display.create/set_primary)
MCP_DENY_PATTERNS = [
    "input.intercept_*",
    "security.*",
    "display.create",
    "display.set_primary",
    "display.release",
    "recording.mode",
    "rag.register_token",
    "kinematics.import",
    "kinematics.export",
]


def _matches_any(method: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(method, pat) for pat in patterns)


class SessionManager:
    """Issues per-role tokens stored with 0600 permissions and validates IPC requests."""

    def __init__(self, token_dir: str | Path, script_allowed_methods: list[str] | None = None) -> None:
        self.token_dir = Path(token_dir)
        self.token_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.token_dir, 0o700)
        except OSError:
            pass
        self.script_allowed_methods = script_allowed_methods or [
            "mouse.*",
            "key.*",
            "ime.*",
            "screen.*",
            "ocr.*",
            "rag.query",
            "macro.*",
            "kinematics.get",
            "kinematics.import",
            "kinematics.export",
            "display.status",
            "input.status",
            "system.wait",
            "system.status",
        ]
        self.tokens: dict[str, Role] = {}
        self.role_tokens: dict[Role, str] = {}
        for role in ("gui", "mcp", "script"):
            self._issue_token(role)  # type: ignore[arg-type]

    def _issue_token(self, role: Role) -> str:
        tok = secrets.token_hex(24)
        self.tokens[tok] = role
        self.role_tokens[role] = tok
        path = self.token_dir / f"{role}.token"
        path.write_text(tok + "\n", encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return tok

    def authenticate(self, token: str | None) -> Role | None:
        if not token:
            return None
        return self.tokens.get(token.strip())

    def is_allowed(self, role: Role, method: str) -> bool:
        if role == "gui":
            return True
        if role == "mcp":
            return not _matches_any(method, MCP_DENY_PATTERNS)
        if role == "script":
            return _matches_any(method, self.script_allowed_methods)
        return False


def read_token(role: Role, token_dir: str | Path = "/tmp/vinput-agent-tokens") -> str:
    """Read a role token from disk."""
    path = Path(token_dir) / f"{role}.token"
    if not path.is_file():
        raise FileNotFoundError(f"Token file not found: {path}. Is the vinput-agent daemon running?")
    return path.read_text(encoding="utf-8").strip()
