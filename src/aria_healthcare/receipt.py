"""Unified, verifiable SHA-256 receipt envelope for read-only research outputs.

A receipt is attached under the `receipt` key of a tool result. Its
`canonical_payload_sha256` is the SHA-256 of the canonical JSON form (sorted keys,
compact separators, UTF-8, no NaN) of every other top-level field of that result, so a
reader can recompute it and detect any later change to the output. `generated_at` lives
inside the receipt and is therefore not part of the hashed payload. A receipt lets a
reader check that an output is unchanged; it does not authenticate the underlying data.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

SCHEMA_VERSION = "service.receipt.v1"
CANONICAL_FORM = "sorted keys, compact separators, UTF-8"
_HEX64 = re.compile(r"[0-9a-f]{64}")


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def payload_sha256(output) -> str:
    """Hash every top-level field of `output` except `receipt`."""
    return sha256_hex(canonical({k: v for k, v in output.items() if k != "receipt"}))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_receipt(output, *, service, tool, input_sha256=None, generated_at=None, **flags) -> dict:
    if not isinstance(output, dict):
        raise TypeError("receipt payload must be an object")
    if input_sha256 is None:
        candidate = output.get("input_sha256")
        input_sha256 = candidate if isinstance(candidate, str) and _HEX64.fullmatch(candidate) else None
    receipt = {
        "schema_version": SCHEMA_VERSION,
        "service": service,
        "tool": tool,
        "generated_at": generated_at or _now(),
        "algorithm": "sha256",
        "canonical_form": CANONICAL_FORM,
        "canonical_payload_sha256": payload_sha256(output),
        "input_sha256": input_sha256,
        "read_only": True,
    }
    receipt.update(flags)
    return receipt


def attach_receipt(output, *, service, tool, input_sha256=None, generated_at=None, **flags):
    """Return a shallow copy of `output` with a `receipt` envelope added."""
    if not isinstance(output, dict):
        return output
    receipt = build_receipt(output, service=service, tool=tool, input_sha256=input_sha256,
                            generated_at=generated_at, **flags)
    stamped = dict(output)
    stamped["receipt"] = receipt
    return stamped


def verify_receipt(output) -> bool:
    """True only if `output` carries a receipt whose payload hash still matches."""
    if not isinstance(output, dict):
        return False
    receipt = output.get("receipt")
    if not isinstance(receipt, dict) or receipt.get("schema_version") != SCHEMA_VERSION:
        return False
    recorded = receipt.get("canonical_payload_sha256")
    if not isinstance(recorded, str) or not _HEX64.fullmatch(recorded):
        return False
    try:
        return recorded == payload_sha256(output)
    except (TypeError, ValueError):
        return False
