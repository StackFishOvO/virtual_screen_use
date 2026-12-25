"""Cross-platform machine fingerprint collection & tolerance verification.

On macOS: prefers the compiled native helper (`platform/apple/build/vscreen_machine_code`)
using IOKit / sysctl / diskutil / getifaddrs.
On Linux/Windows: collects platform hardware identifiers via standard OS interfaces.
Raw serial numbers, UUIDs, and MAC addresses are NEVER returned in logs or stored in baselines;
only salted SHA-256 digests are kept.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import platform
import subprocess
import sys
from typing import Any

SALT = "vscreen-machine-code-v1"
MAX_ALLOWED_CHANGES = 1
REPO_ROOT = Path(__file__).resolve().parent.parent
APPLE_HELPER = REPO_ROOT / "platform" / "apple" / "build" / "vscreen_machine_code"


def _digest(component: str, value: str) -> str:
    payload = f"{SALT}|{component}|{value}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _combined(component_hashes: dict[str, str]) -> str:
    canonical = "\n".join(f"{k}={component_hashes[k]}" for k in sorted(component_hashes))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class FingerprintResult:
    ok: bool
    status: str  # "ok" | "unsupported" | "error"
    platform: str
    component_hashes: dict[str, str]
    fingerprint: str
    meta: dict[str, Any]
    error: str | None = None


def _collect_via_apple_helper() -> FingerprintResult | None:
    if sys.platform != "darwin" or not APPLE_HELPER.is_file():
        return None
    try:
        proc = subprocess.run(
            [str(APPLE_HELPER), "--json"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout)
        return FingerprintResult(
            ok=True,
            status="ok",
            platform="darwin",
            component_hashes=dict(data["componentHashes"]),
            fingerprint=str(data["fingerprint"]),
            meta=dict(data.get("meta", {})),
        )
    except Exception:
        return None


def _read_first_line(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""


def _collect_fallback() -> FingerprintResult:
    raw: dict[str, str] = {}
    meta: dict[str, Any] = {
        "os": sys.platform,
        "machine": platform.machine(),
        "max_allowed_component_changes": MAX_ALLOWED_CHANGES,
    }
    if sys.platform.startswith("linux"):
        raw["machine_id"] = _read_first_line("/etc/machine-id") or _read_first_line("/var/lib/dbus/machine-id")
        raw["board_serial"] = _read_first_line("/sys/class/dmi/id/board_serial")
        raw["product_uuid"] = _read_first_line("/sys/class/dmi/id/product_uuid")
        raw["cpu_model"] = platform.processor() or platform.machine()
    elif sys.platform == "win32":
        raw["node"] = platform.node()
        raw["cpu_model"] = platform.processor() or platform.machine()
        raw["machine"] = platform.machine()
    else:
        raw["hw_model"] = platform.machine()
        raw["node"] = platform.node()

    # Keep only non-empty hashed values
    hashes = {k: _digest(k, v) for k, v in raw.items() if v}
    fp = _combined(hashes)
    return FingerprintResult(
        ok=bool(hashes),
        status="ok" if hashes else "unsupported",
        platform=sys.platform,
        component_hashes=hashes,
        fingerprint=fp,
        meta=meta,
    )


def collect_fingerprint() -> FingerprintResult:
    """Collect hardware fingerprint using native helper when available."""
    apple = _collect_via_apple_helper()
    if apple is not None:
        return apple
    return _collect_fallback()


def save_baseline(path: str | Path, fp: FingerprintResult | None = None) -> dict[str, Any]:
    """Explicitly write a new baseline file (must be separate from daily verification)."""
    current = fp or collect_fingerprint()
    baseline = {
        "version": 1,
        "algorithm": f"sha256({SALT}|component|value); combined=sha256(sorted name=hash)",
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "platform": current.platform,
        "componentHashes": current.component_hashes,
        "fingerprint": current.fingerprint,
        "meta": current.meta,
    }
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(baseline, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return baseline


def load_baseline(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def verify_against_baseline(
    baseline_hashes: dict[str, str],
    current_hashes: dict[str, str],
    max_allowed_changes: int = MAX_ALLOWED_CHANGES,
) -> dict[str, Any]:
    """Allow <= max_allowed_changes (default 1) component changes; reject >= 2."""
    keys = sorted(set(baseline_hashes) | set(current_hashes))
    changed = [k for k in keys if baseline_hashes.get(k) != current_hashes.get(k)]
    allowed = len(changed) <= max_allowed_changes
    return {
        "allowed": allowed,
        "changed": changed,
        "changed_count": len(changed),
        "total": len(keys),
        "max_allowed_changes": max_allowed_changes,
    }


def verify_baseline_file(
    path: str | Path,
    *,
    tolerance: int = MAX_ALLOWED_CHANGES,
    current: FingerprintResult | None = None,
) -> dict[str, Any]:
    """Startup gate: verify current machine against a baseline file.

    Returns a dict with `ok`, `status` and `error`. Missing/corrupt baselines
    and changed-component counts over `tolerance` are rejected.
    """
    p = Path(path)
    if not p.is_file():
        return {
            "ok": False,
            "status": "baseline_missing",
            "baseline_path": str(p),
            "error": f"fingerprint baseline not found: {p}",
        }
    try:
        baseline = load_baseline(p)
        baseline_hashes = dict(baseline.get("componentHashes", {}))
    except (OSError, ValueError, TypeError) as exc:
        return {
            "ok": False,
            "status": "baseline_invalid",
            "baseline_path": str(p),
            "error": f"fingerprint baseline unreadable: {exc}",
        }
    if not baseline_hashes:
        return {
            "ok": False,
            "status": "baseline_invalid",
            "baseline_path": str(p),
            "error": "fingerprint baseline has no component hashes",
        }
    cur = current or collect_fingerprint()
    if not cur.ok:
        return {
            "ok": False,
            "status": "unsupported",
            "baseline_path": str(p),
            "error": f"cannot collect machine fingerprint: {cur.status}",
        }
    verdict = verify_against_baseline(baseline_hashes, cur.component_hashes, tolerance)
    ok = bool(verdict["allowed"])
    return {
        "ok": ok,
        "status": "ok" if ok else "rejected",
        "baseline_path": str(p),
        "tolerance": tolerance,
        "changed": verdict["changed"],
        "changed_count": verdict["changed_count"],
        "total": verdict["total"],
        "fingerprint": cur.fingerprint,
        "error": None if ok else f"hardware fingerprint changed in {verdict['changed_count']} components (tolerance={tolerance})",
    }
