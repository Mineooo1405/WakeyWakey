"""Effective per-project wake policy shown by the laptop CLI.

The bridge reads the same ``projects/<project>.json`` file at delivery time.
Keep the fallback and field semantics here identical to
``effectiveWakePolicy`` in ``plugin/wakey-bridge.js``.
"""
from __future__ import annotations

import math
from typing import Any


DEFAULT_SUCCESSES = "wake"
DEFAULT_MAX_HOLD_MIN = 30.0


def effective(data: Any) -> dict[str, Any]:
    """Return what the plugin uses: defaults fill missing or invalid fields."""
    result: dict[str, Any] = {
        "successes": DEFAULT_SUCCESSES,
        "max_hold_min": DEFAULT_MAX_HOLD_MIN,
    }
    if not isinstance(data, dict):
        return result
    policy = data.get("wake_policy")
    if not isinstance(policy, dict):
        policy = data.get("wakePolicy")
    if not isinstance(policy, dict):
        return result

    raw_successes = policy.get("successes")
    if isinstance(raw_successes, str):
        successes = raw_successes.strip().lower()
        if successes in ("hold", "wake"):
            result["successes"] = successes

    raw_minutes = policy.get("max_hold_min")
    if raw_minutes is not None and not isinstance(raw_minutes, bool):
        try:
            minutes = float(raw_minutes)
        except (TypeError, ValueError):
            minutes = float("nan")
        if math.isfinite(minutes) and minutes > 0:
            result["max_hold_min"] = minutes
    return result


def describe(policy: dict[str, Any]) -> str:
    """One-line policy text shared by ``wakey policy`` and ``wakey up``."""
    return f"successes={policy['successes']} max_hold_min={policy['max_hold_min']}"
