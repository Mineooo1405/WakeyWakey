"""Which project-config changes can be applied to a running observer.

The project agent may describe new job families (``wakey family add``).  Mounts,
GPU policy, network/secret settings, wake policy and the container pattern need
the operator: they change what a daemon may run or where it may write, and some
of them cannot be swapped under a live monitor without losing an exit.

This module is deliberately small and dependency-free so the CLI uses the same
classification as the daemon's tick-boundary reload.
"""
from __future__ import annotations

from typing import Any


class ConfigChangeError(ValueError):
    """A config cannot be hot-reloaded, or the project agent may not change it."""


# These are the only top-level sections a project agent may change.  Everything
# else (mounts, gpus, wake, images, target, remote, env, the default family,
# ...) is operator-owned.
HOT_RELOAD_FIELDS = frozenset({"families", "family_match"})

# Progress reporting may be tuned on an existing family.  Its resource limits
# and image stay operator-owned: a project agent may create a *new* family only
# with the conservative launcher defaults, never widen an existing allocation.
FAMILY_PROGRESS_FIELDS = frozenset({
    "progress_check_at", "checkpoint_at", "progress_regex", "total_steps", "expect_min",
})
NEW_FAMILY_FIELDS = FAMILY_PROGRESS_FIELDS | frozenset({
    "timeout_min", "output_gb", "max_concurrent",
})


def changed_paths(before: Any, after: Any, prefix: str = "") -> list[str]:
    """Leaf paths whose values differ between two normalized config snapshots."""
    if isinstance(before, dict) and isinstance(after, dict):
        paths: list[str] = []
        for key in sorted(set(before) | set(after)):
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in before or key not in after:
                paths.append(path)
            else:
                paths.extend(changed_paths(before[key], after[key], path))
        return paths
    if before != after:
        return [prefix or "<root>"]
    return []


def is_hot_reload_path(path: str) -> bool:
    return any(path == field or path.startswith(field + ".") for field in HOT_RELOAD_FIELDS)


def blocked_changes(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Changed paths a project agent may not publish to a running project."""
    blocked = [path for path in changed_paths(before, after)
               if not is_hot_reload_path(path)]
    old_families = before.get("families") if isinstance(before.get("families"), dict) else {}
    new_families = after.get("families") if isinstance(after.get("families"), dict) else {}
    for name in sorted(set(old_families) | set(new_families)):
        path = f"families.{name}"
        if name not in old_families:
            entry = new_families.get(name)
            if not isinstance(entry, dict):
                blocked.append(path)
                continue
            extra = set(entry) - NEW_FAMILY_FIELDS
            # New self-service families get output_gb 5, max_concurrent 1 and
            # timeout 60..10080.  Existing allocation limits are never widened.
            if (extra or float(entry.get("output_gb", -1)) != 5.0
                    or int(entry.get("max_concurrent", 0)) != 1
                    or not 60 <= int(entry.get("timeout_min", 0)) <= 10080):
                blocked.append(path)
        elif name not in new_families:
            blocked.append(path)
        elif old_families[name] != new_families[name]:
            old_entry = old_families[name] if isinstance(old_families[name], dict) else {}
            new_entry = new_families[name] if isinstance(new_families[name], dict) else {}
            for key in sorted(set(old_entry) | set(new_entry)):
                if old_entry.get(key) != new_entry.get(key) and key not in FAMILY_PROGRESS_FIELDS:
                    blocked.append(f"{path}.{key}")

    old_match = before.get("family_match") if isinstance(before.get("family_match"), list) else []
    new_match = after.get("family_match") if isinstance(after.get("family_match"), list) else []
    # New patterns may be inserted (self-service prepends for literal-prefix
    # precedence).  Every old rule must still be present in the same relative
    # order, so an existing rename/reorder/retarget is operator-only.  A new
    # rule may target only a family created by this same change: otherwise an
    # agent could route jobs to an operator-owned large allocation without
    # adding any resource field itself.
    added_families = set(new_families) - set(old_families)
    at = 0
    match_blocked = False
    for entry in new_match:
        if at < len(old_match) and entry == old_match[at]:
            at += 1
            continue
        if not isinstance(entry, dict) or entry.get("family") not in added_families:
            if not match_blocked:
                blocked.append("family_match")
                match_blocked = True
    if at != len(old_match):
        if not match_blocked:
            blocked.append("family_match")
    return blocked


def hot_reload_changes(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Changed paths the daemon can safely adopt at its next tick boundary."""
    blocked = set(blocked_changes(before, after))
    return [path for path in changed_paths(before, after) if path not in blocked]


def refusal(before: dict[str, Any], after: dict[str, Any]) -> str:
    """One-line reason when a project-agent change is not allowed; else empty."""
    blocked = blocked_changes(before, after)
    if not blocked:
        return ""
    shown = ", ".join(blocked[:8])
    more = f" (+{len(blocked) - 8} more)" if len(blocked) > 8 else ""
    return f"operator approval required for project config change: {shown}{more}"
