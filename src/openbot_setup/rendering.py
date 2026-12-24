from __future__ import annotations

import copy
import hashlib
import json
import os
import sys
from typing import Any

from .domain import FieldChange, Plan

_GREEN = "\033[32m"
_YELLOW = "\033[33m"
_RED = "\033[31m"
_BOLD = "\033[1m"
_RESET = "\033[0m"


def should_use_color(no_color_flag: bool) -> bool:
    if no_color_flag:
        return False
    if os.environ.get("NO_COLOR") is not None and os.environ.get("NO_COLOR") != "":
        return False
    if os.environ.get("CI"):
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    return sys.stdout.isatty()


def _paint(text: str, ansi: str, *, color: bool) -> str:
    if not color:
        return text
    return f"{ansi}{text}{_RESET}"


def _format_value(value: Any, *, sensitive: bool) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True)
    if sensitive or len(encoded) > 120:
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:12]
        return f"sha256:{digest}"
    return encoded


def _sanitize_preferences_value(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    memory_source = value.get("memorySource")
    if not isinstance(memory_source, dict) or "apiKey" not in memory_source:
        return value
    sanitized = copy.deepcopy(value)
    sanitized["memorySource"]["apiKey"] = _format_value(
        memory_source["apiKey"],
        sensitive=True,
    )
    return sanitized


def _format_dict_diff_lines(
    prefix: str,
    before_map: dict[str, Any],
    after_map: dict[str, Any],
    action: str,
) -> list[str]:
    if action == "create":
        return [
            f"      + {prefix}.{key}: {_format_value(after_map[key], sensitive=False)}"
            for key in sorted(after_map)
        ]
    lines: list[str] = []
    for key in sorted(set(before_map) | set(after_map)):
        in_before = key in before_map
        in_after = key in after_map
        if not in_before:
            after_val = _format_value(after_map[key], sensitive=False)
            lines.append(f"      + {prefix}.{key}: {after_val}")
        elif not in_after:
            before_val = _format_value(before_map[key], sensitive=False)
            lines.append(f"      - {prefix}.{key}: {before_val}")
        elif before_map[key] != after_map[key]:
            before_val = _format_value(before_map[key], sensitive=False)
            after_val = _format_value(after_map[key], sensitive=False)
            lines.append(f"      ~ {prefix}.{key}: {before_val} -> {after_val}")
    return lines


def _format_change_lines(change: FieldChange, action: str) -> list[str]:
    if (
        change.field == "skills"
        and (change.before is None or isinstance(change.before, dict))
        and (change.after is None or isinstance(change.after, dict))
    ):
        before_map = change.before if isinstance(change.before, dict) else {}
        after_map = change.after if isinstance(change.after, dict) else {}
        return _format_dict_diff_lines("skills", before_map, after_map, action)
    if (
        change.field == "contextCompactionSizes"
        and (change.before is None or isinstance(change.before, list))
        and (change.after is None or isinstance(change.after, list))
    ):
        before_map = {
            str(item["provider"]): item.get("tokens")
            for item in (change.before or [])
            if isinstance(item, dict) and isinstance(item.get("provider"), str) and "tokens" in item
        }
        after_map = {
            str(item["provider"]): item.get("tokens")
            for item in (change.after or [])
            if isinstance(item, dict) and isinstance(item.get("provider"), str) and "tokens" in item
        }
        return _format_dict_diff_lines("contextCompactionSizes", before_map, after_map, action)
    if (
        change.field == "mcpServers"
        and (change.before is None or isinstance(change.before, list))
        and (change.after is None or isinstance(change.after, list))
    ):
        before_set = {str(item) for item in (change.before or [])}
        after_set = {str(item) for item in (change.after or [])}
        if action == "create":
            if not after_set:
                return ["      + mcpServers: []"]
            return [
                f"      + mcpServers: {json.dumps(name, ensure_ascii=False)}"
                for name in sorted(after_set)
            ]
        lines = [
            f"      + mcpServers: {json.dumps(name, ensure_ascii=False)}"
            for name in sorted(after_set - before_set)
        ]
        lines.extend(
            f"      - mcpServers: {json.dumps(name, ensure_ascii=False)}"
            for name in sorted(before_set - after_set)
        )
        return lines
    if (
        change.field == "sidebarSections"
        and (change.before is None or isinstance(change.before, list))
        and (change.after is None or isinstance(change.after, list))
    ):
        before_map = {
            str(item["name"]): item
            for item in (change.before or [])
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        after_map = {
            str(item["name"]): item
            for item in (change.after or [])
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        lines = []
        for sec_name in sorted(set(before_map) | set(after_map)):
            sec_label = json.dumps(sec_name, ensure_ascii=False)
            in_before = sec_name in before_map
            in_after = sec_name in after_map
            if not in_before:
                after_val = _format_value(after_map[sec_name], sensitive=False)
                lines.append(f"      + sidebarSections.{sec_label}: {after_val}")
            elif not in_after:
                before_val = _format_value(before_map[sec_name], sensitive=False)
                lines.append(f"      - sidebarSections.{sec_label}: {before_val}")
            elif before_map[sec_name] != after_map[sec_name]:
                b_item = before_map[sec_name]
                a_item = after_map[sec_name]
                for sub in ("parent", "agentKeys", "channelKeys"):
                    b_sub = b_item.get(sub)
                    a_sub = a_item.get(sub)
                    if (sub in b_item) != (sub in a_item) or b_sub != a_sub:
                        before_val = _format_value(b_sub, sensitive=False)
                        after_val = _format_value(a_sub, sensitive=False)
                        lines.append(
                            f"      ~ sidebarSections.{sec_label}.{sub}: {before_val} -> {after_val}"
                        )
        return lines
    before_raw = (
        _sanitize_preferences_value(change.before)
        if change.field == "preferences"
        else change.before
    )
    after_raw = (
        _sanitize_preferences_value(change.after)
        if change.field == "preferences"
        else change.after
    )
    after = _format_value(after_raw, sensitive=change.sensitive)
    if action == "create":
        return [f"      + {change.field}: {after}"]
    before = _format_value(before_raw, sensitive=change.sensitive)
    return [f"      ~ {change.field}: {before} -> {after}"]


def render_plan(plan: Plan, *, color: bool = False) -> str:
    if not plan.operations:
        return "No changes.\n"

    lines: list[str] = []
    added = 0
    changed = 0
    destroyed = 0

    for op in plan.operations:
        if op.action == "create":
            symbol = _paint("+", _GREEN, color=color)
            added += 1
        elif op.action == "delete":
            symbol = _paint("-", _RED, color=color)
            destroyed += 1
        else:
            symbol = _paint("~", _YELLOW, color=color)
            changed += 1
        target_label = f"{op.resource_type} {json.dumps(op.key, ensure_ascii=False)}"
        if op.name and op.name != op.key:
            target_label = f"{target_label} ({json.dumps(op.name, ensure_ascii=False)})"
        lines.append(f"  {symbol} {target_label}")
        for field_change in op.changes:
            lines.extend(_format_change_lines(field_change, op.action))

    summary = _paint(
        f"Plan: {added} to add, {changed} to change, {destroyed} to destroy.",
        _BOLD,
        color=color,
    )
    lines.append("")
    lines.append(summary)
    return "\n".join(lines) + "\n"