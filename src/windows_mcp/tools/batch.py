"""Batch tool — run several desktop actions in one MCP call with one screenshot."""

import json
import math
import time
from collections.abc import Callable
from typing import Any

from fastmcp import Context
from mcp.types import ToolAnnotations
from windows_mcp.desktop.utils import as_bool as _as_bool
from windows_mcp.desktop.utils import as_int_list as _as_int_list
from windows_mcp.infrastructure import with_analytics
from windows_mcp.infrastructure.config import resolve_capture_target
from windows_mcp.tools._snapshot_helpers import (
    _as_region,
    build_snapshot_response,
    capture_desktop_state,
)
from windows_mcp.tools.input import (
    _as_loc,
    do_click,
    do_move,
    do_scroll,
    do_shortcut,
    do_type,
)

_WAIT_ACTION_NAMES = {"wait", "pause", "sleep", "delay"}
_SHORTCUT_ACTION_NAMES = {"shortcut", "key", "keys", "press"}


def _as_actions(value: list[dict[str, Any]] | str) -> list[dict[str, Any]]:
    """Accept a list of action dicts or its JSON-string form."""
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, list) or not value:
        raise ValueError("actions must be a non-empty list of action objects")
    for index, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"actions[{index}] must be an object")
    return value


def _as_float(value: object, name: str, *, maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"{name} must be a finite number of 0 or more")
    if maximum is not None and result > maximum:
        raise ValueError(f"{name} must be at most {maximum} seconds")
    return result


def _as_int(value: object, name: str, default: int | None = None) -> int:
    if value is None and default is not None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _action_name(item: dict[str, Any], index: int) -> str:
    raw = item.get("action", item.get("tool"))
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"actions[{index}] needs an 'action' string")
    return raw.strip().lower()


def _run_action(desktop: Any, name: str, item: dict[str, Any]) -> str:
    if name == "click":
        return do_click(
            desktop,
            loc=item.get("loc"),
            label=item.get("label"),
            button=item.get("button", "left"),
            clicks=_as_int(item.get("clicks"), "clicks", 1),
        )

    if name == "move":
        return do_move(
            desktop,
            loc=item.get("loc"),
            label=item.get("label"),
            drag=item.get("drag", False),
            from_loc=item.get("from_loc"),
            duration=item.get("duration"),
        )

    if name == "type":
        if "text" not in item or not isinstance(item.get("text"), str):
            raise ValueError("type action needs a string 'text'")
        return do_type(
            desktop,
            text=item["text"],
            loc=item.get("loc"),
            label=item.get("label"),
            clear=_as_bool(item.get("clear", False), "clear"),
            caret_position=item.get("caret_position", "idle"),
            press_enter=_as_bool(item.get("press_enter", False), "press_enter"),
        )

    if name == "scroll":
        return do_scroll(
            desktop,
            loc=item.get("loc"),
            label=item.get("label"),
            type=item.get("type", item.get("axis", "vertical")),
            direction=item.get("direction", "down"),
            wheel_times=_as_int(item.get("wheel_times"), "wheel_times", 1),
        )

    if name in _SHORTCUT_ACTION_NAMES:
        shortcut = item.get("shortcut", item.get("key", item.get("keys")))
        if isinstance(shortcut, (list, tuple)):
            shortcut = "+".join(str(part) for part in shortcut)
        return do_shortcut(desktop, shortcut)

    if name in _WAIT_ACTION_NAMES:
        raw_duration = item.get(
            "duration", item.get("seconds", item.get("pause") if name != "pause" else None)
        )
        if raw_duration is None:
            if name == "pause":
                raw_duration = 0.5
            else:
                raise ValueError("wait action needs 'duration' in seconds")
        seconds = _as_float(raw_duration, "duration", maximum=300.0)
        time.sleep(seconds)
        return f"Waited for {seconds:g} seconds."

    raise ValueError(f"Unknown action '{name}'. Supported: click, move, type, scroll, shortcut/key, wait, pause")


def register(mcp: Any, *, get_desktop: Callable[[], Any], get_analytics: Callable[[], Any]) -> None:
    @mcp.tool(
        name="Batch",
        description=(
            "Runs an ordered list of desktop actions in one call and returns a short result "
            "for each action plus one screenshot at the end. Use it to save round trips for "
            "multi-step work: several clicks, moves, typing, scrolls, shortcuts and waits. "
            "Each action is an object with 'action' set to one of: "
            "'click' (loc, label, button, clicks), 'move' (loc, label, drag, from_loc, duration), "
            "'type' (text, loc, label, clear, caret_position, press_enter), "
            "'scroll' (loc, label, type, direction, wheel_times), "
            "'shortcut' or 'key' (shortcut or key, e.g. 'ctrl+c'), "
            "'wait' or 'pause' (duration in seconds). "
            "Each action can also set 'pause' (seconds to wait after it). The top-level 'pause' "
            "sets a default pause between steps. Stops on the first error and reports which step "
            "failed. Labels refer to the last Snapshot that requested use_ui_tree=True. "
            "The final screenshot uses the configured default display/region unless display or "
            "region is passed here."
        ),
        annotations=ToolAnnotations(
            title="Batch",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    @with_analytics(get_analytics(), "Batch-Tool", run_sync_in_thread=False)
    def batch_tool(
        actions: list[dict[str, Any]] | str,
        pause: float | int | str = 0,
        display: list[int] | str | None = None,
        region: list[int] | str | None = None,
        ctx: Context = None,
    ):
        desktop = get_desktop()
        action_list = _as_actions(actions)
        default_pause = _as_float(pause, "pause", maximum=300.0)

        lines: list[str] = []
        succeeded = 0
        failed_step: tuple[int, str, str] | None = None
        total = len(action_list)

        for index, item in enumerate(action_list, start=1):
            name = _action_name(item, index)
            try:
                message = _run_action(desktop, name, item)
            except Exception as exc:
                failed_step = (index, name, str(exc))
                lines.append(f"{index}. {name} ERROR: {exc}")
                break
            succeeded += 1
            lines.append(f"{index}. {name} ok: {message}")
            if index < total:
                step_pause_raw = item.get("pause", default_pause)
                step_pause = _as_float(step_pause_raw, f"actions[{index}].pause", maximum=300.0)
                if step_pause:
                    time.sleep(step_pause)

        if failed_step is None:
            report = f"Batch: {succeeded}/{total} actions succeeded."
        else:
            index, name, error = failed_step
            skipped = total - index
            report = f"Batch: stopped at step {index} of {total} ({name}): {error}."
            if skipped:
                report += f" Skipped {skipped} remaining action(s)."
        report += "\n" + "\n".join(lines)

        try:
            resolved_display, resolved_region = resolve_capture_target(
                _as_int_list(display, "display"), _as_region(region)
            )
            capture_result = capture_desktop_state(
                desktop,
                use_vision=True,
                use_dom=False,
                use_annotation=False,
                use_ui_tree=False,
                width_reference_line=None,
                height_reference_line=None,
                display=resolved_display,
                region=resolved_region,
                tool_name="Batch tool",
            )
        except Exception as exc:
            return [f"{report}\n\nScreenshot after batch failed: {exc}"]

        response = build_snapshot_response(
            capture_result,
            include_ui_details=False,
            ui_detail_note="UI Tree: Skipped for fast batch capture. Call Snapshot with use_ui_tree=True when you need interactive or scrollable elements.",
        )
        response[0] = f"{report}\n\n{response[0]}"
        return response
