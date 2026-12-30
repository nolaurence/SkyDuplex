"""UI perception, `@eN` element-ref resolution, fast-turn prompt assembly, and step diagnostics.

Extracted from `runtime.py` to keep `SkyDiveRuntime` focused on async orchestration and
KV-cache lifecycle while exposing pure, unit-testable functions for perception & prompt assembly.
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable

from ..actions.ui_tree import (
    ResolvedUIElement,
    UIElementsSnapshot,
    capture_active_ui_elements,
    parse_ui_refs_from_text,
)
from ..llm.client import extract_reasoning_tokens
from ..types import ActionCommand, ActionResult, ScreenFrame, format_ts
from .frame_utils import format_resolution_note

FAST_OUTPUT_DIRECTIVE = (
    "Emit exactly one GUI command, or stream the full sequence of screen overlay lines followed by done, "
    'or reply with `say "..."` + `done` (never output `noop` to a direct user request). No thinking or prose.'
)


async def capture_ui_tree_snapshot(
    *,
    enabled: bool,
    has_custom_provider: bool,
    dry_run: bool,
    target: str,
    max_nodes: int,
    timeout_ms: int,
) -> UIElementsSnapshot | None:
    """Capture raw OS UI elements snapshot off the event loop (silently returns None on fallback)."""
    if not enabled or has_custom_provider or dry_run:
        return None
    if target not in ("macos", "windows"):
        return None
    try:
        return await asyncio.to_thread(
            capture_active_ui_elements,
            target=target,
            max_nodes=max_nodes,
            timeout_ms=timeout_ms,
        )
    except Exception:
        return None


async def capture_ui_tree_observation(
    frame: ScreenFrame | None,
    *,
    enabled: bool,
    custom_provider: Callable[[ScreenFrame | None], str] | None,
    dry_run: bool,
    target: str,
    max_nodes: int,
    timeout_ms: int,
    coord_space: str,
    prefetched: UIElementsSnapshot | None = None,
    query: str = "",
    allow_without_frame: bool = False,
) -> tuple[str, dict[str, ResolvedUIElement], bool]:
    """Capture active-window UI elements summary, `@eN` ref map, and density flag."""
    if not enabled or (frame is None and not allow_without_frame):
        return "", {}, False
    if custom_provider is not None:
        try:
            txt = custom_provider(frame)
            if not txt:
                return "", {}, False
            formatted = str(txt).strip() + "\n"
            control_lines = [ln for ln in formatted.splitlines() if ln.lstrip().startswith("- ")]
            return formatted, parse_ui_refs_from_text(formatted), len(control_lines) >= 6
        except Exception:
            return "", {}, False
    snap = prefetched
    if snap is None:
        if dry_run or target not in ("macos", "windows"):
            return "", {}, False
        try:
            snap = await asyncio.to_thread(
                capture_active_ui_elements,
                target=target,
                max_nodes=max_nodes,
                timeout_ms=timeout_ms,
            )
        except Exception:
            return "", {}, False
    if snap is None or not snap.elements:
        return "", {}, False
    summary, refs = snap.build_prompt_and_refs(
        coord_space=coord_space,
        frame=frame,
        max_nodes=max_nodes,
        query=query,
    )
    return summary, refs, snap.is_dense_enough()


async def capture_ui_tree_note_and_refs(
    frame: ScreenFrame | None,
    *,
    enabled: bool,
    custom_provider: Callable[[ScreenFrame | None], str] | None,
    dry_run: bool,
    target: str,
    max_nodes: int,
    timeout_ms: int,
    coord_space: str,
    prefetched: UIElementsSnapshot | None = None,
    query: str = "",
) -> tuple[str, dict[str, ResolvedUIElement]]:
    """Format compact active-window UI elements summary AND its `@eN` ref map (silent empty fallback)."""
    summary, refs, _ = await capture_ui_tree_observation(
        frame,
        enabled=enabled,
        custom_provider=custom_provider,
        dry_run=dry_run,
        target=target,
        max_nodes=max_nodes,
        timeout_ms=timeout_ms,
        coord_space=coord_space,
        prefetched=prefetched,
        query=query,
        allow_without_frame=False,
    )
    return summary, refs


def resolve_element_refs(
    cmd: ActionCommand,
    active_ui_refs: dict[str, ResolvedUIElement],
) -> tuple[ActionCommand | None, str | None]:
    """Resolve `@eN` element references against the active snapshot (fail-closed `STALE_REF` if missing)."""
    args = cmd.args
    if "ref" not in args and "ref2" not in args:
        return cmd, None

    verb = cmd.verb.lower()
    new_args = dict(args)

    if "ref" in args:
        ref1 = str(args["ref"]).strip().lstrip("@").lower()
        el1 = active_ui_refs.get(ref1)
        if el1 is None:
            return (
                None,
                f"STALE_REF: @{ref1} is not in the current UI snapshot; re-check Active UI elements or use exact X Y coordinates",
            )
        if verb == "drag":
            new_args["x1"] = el1.x
            new_args["y1"] = el1.y
            if el1.snapshot_id:
                new_args["display_x1"] = el1.cx
                new_args["display_y1"] = el1.cy
        else:
            new_args["x"] = el1.x
            new_args["y"] = el1.y
            if el1.snapshot_id:
                new_args["display_x"] = el1.cx
                new_args["display_y"] = el1.cy
        new_args["ref"] = el1.ref
        if el1.label:
            new_args["ref_label"] = el1.label
        if el1.role:
            new_args["ref_role"] = el1.role

    if "ref2" in args:
        ref2 = str(args["ref2"]).strip().lstrip("@").lower()
        el2 = active_ui_refs.get(ref2)
        if el2 is None:
            return (
                None,
                f"STALE_REF: @{ref2} is not in the current UI snapshot; re-check Active UI elements or use exact X Y coordinates",
            )
        new_args["x2"] = el2.x
        new_args["y2"] = el2.y
        if el2.snapshot_id:
            new_args["display_x2"] = el2.cx
            new_args["display_y2"] = el2.cy
        new_args["ref2"] = el2.ref
        if el2.label:
            new_args["ref2_label"] = el2.label

    return ActionCommand(verb=cmd.verb, args=new_args, raw=cmd.raw, emitted_at=cmd.emitted_at), None


def detect_action_cycle(sigs: list[str]) -> int:
    """Return cycle length (1, 2, or 3) if recent actions are repeating/oscillating, else 0."""
    for k in (1, 2, 3):
        if len(sigs) >= 2 * k and sigs[-k:] == sigs[-2 * k : -k]:
            return k
    return 0


def build_reflect_loop_note(
    *,
    cycle_len: int,
    recent_signatures: list[str],
    consecutive_waits: int,
    fast_gave_up_noop: bool,
) -> str:
    """Build the diagnostic loop/stall warning injected into `[MODE: LOW_THINK_REFLECT]`."""
    if cycle_len > 0:
        return (
            f"Fast executor entered a {cycle_len}-step repeating loop ({' -> '.join(recent_signatures[-cycle_len:])}). "
            "Abandon this failing sequence and choose a completely different strategy toward the main goal."
        )
    if consecutive_waits >= 6:
        return (
            f"Fast executor waited {consecutive_waits} consecutive steps without acting. "
            "Check the latest screen state and decide whether to act now or conclude."
        )
    if fast_gave_up_noop:
        return (
            "Fast executor emitted `noop` without answering or acting on the user's direct request. "
            "Do not leave a user request unanswered: set task_completed=false, should_continue=true, and instruct the fast executor to reply via `say \"...\"` + `done` or perform the requested action."
        )
    return ""


def build_fast_action_user_text(
    *,
    mode: str,
    goal: str,
    source: str,
    step: int,
    max_steps: int,
    burst_steps: int,
    fast_burst_max_steps: int,
    coord_space: str,
    res_frame: ScreenFrame | None,
    history_path: str = "",
    change_ratio: float = 0.0,
    active_watch_items: list[str] | None = None,
    pending_fast_summary: str = "",
    motion_note: str = "",
    think_update_note: str = "",
    post_action_stale_note: str = "",
    stream_notes: str = "",
    active_plan: str = "",
    recalled_history: str = "",
) -> str:
    """Assemble the `[MODE: FAST_ACTION]` user prompt text for each turn variant."""
    res_note = format_resolution_note(res_frame, coord_space=coord_space)

    if mode == "instant_clear":
        return f"[MODE: FAST_ACTION]\nUser request ({source}): {goal}"

    if mode == "early_partial":
        return (
            f"[MODE: FAST_ACTION]\n"
            f"Timestamp: {format_ts()}\n"
            f"Trigger: partial_speech (live streaming audio + screen — user is still speaking)\n"
            f"Partial utterance so far: {goal}\n"
            f"{res_note}"
            "Evaluate the live partial speech together with the current screen and ongoing conversation. "
            "If an immediate response is warranted right now, emit ONE safe action (`say \"...\"` for a timely reply, "
            "or a reversible prep action like `open_app`, `open_url`, `scroll`, `click`). "
            "Emit `noop` if still incomplete, nothing needs action yet, or the intent is destructive/irreversible."
        )

    if mode == "proactive_watch":
        active_watch_block = (
            "Active pending watches/tasks (keep monitoring these; do NOT repeat already-resolved alerts):\n"
            + "\n".join(f"- {item}" for item in (active_watch_items or []))
            + "\n"
            if active_watch_items
            else ""
        )
        return (
            f"[MODE: FAST_ACTION]\n"
            f"Timestamp: {format_ts()}\n"
            f"Trigger: proactive_screen_change (changed_area={change_ratio * 100:.1f}%)\n"
            f"{res_note}"
            f"{active_watch_block}"
            "The screen visually changed while you are observing live. Compare this new screenshot against the previous screenshot(s) in the conversation.\n"
            "If the user asked you to monitor, watch, or report/narrate screen changes (or if an active interaction/condition calls for a response), immediately report what changed via `say \"...\"` (plus `done`) or take ONE action; output `noop` ONLY when no watch/narration is active and no proactive assistance is needed."
        )

    if mode == "initial_turn":
        frame_info = (
            f"Initial screenshot seq={res_frame.seq} captured at {res_frame.ts_str} "
            f"(archived in {history_path})."
            if res_frame is not None
            else f"History archived in {history_path}."
        )
        return (
            f"[MODE: FAST_ACTION]\n"
            f"Timestamp: {format_ts()}\n"
            f"User request ({source}): {goal}\n"
            f"{frame_info}\n"
            f"{res_note}"
            f"Step: {step}/{max_steps}\n"
            + FAST_OUTPUT_DIRECTIVE
        )

    if mode == "new_request":
        return (
            f"[MODE: FAST_ACTION]\n"
            f"Timestamp: {format_ts()}\n"
            f"New user request ({source}): {goal}\n"
            f"{res_note}"
            f"Step: {step}/{max_steps}\n"
            + FAST_OUTPUT_DIRECTIVE
        )

    if mode == "fast_closed_loop":
        plan_line = f"Active plan from planner: {active_plan}\n" if active_plan else ""
        return (
            f"[MODE: FAST_ACTION]\n"
            f"Timestamp: {format_ts()}\n"
            f"Goal: {goal}\n"
            f"{res_note}"
            f"Step: {step}/{max_steps} (fast {burst_steps}/{fast_burst_max_steps})\n"
            f"Previous action: {pending_fast_summary}\n"
            f"{motion_note}"
            f"{post_action_stale_note}{stream_notes}"
            f"{plan_line}"
            "Inspect the latest screenshot and stream updates. If complete, emit `done \"brief summary\"`. "
            + FAST_OUTPUT_DIRECTIVE
        )

    # mode == "post_reflect"
    recall_block = (
        f"\nRecalled excerpts from {history_path}:\n{recalled_history}\n"
        if recalled_history
        else "\n"
    )
    return (
        f"[MODE: FAST_ACTION]\n"
        f"Timestamp: {format_ts()}\n"
        f"Goal: {goal}\n"
        f"{res_note}"
        f"Step: {step}/{max_steps}\n"
        f"{think_update_note}"
        f"{post_action_stale_note}{stream_notes}"
        f"Execute the planner's next_action_plan: {active_plan}"
        f"{recall_block}"
        + FAST_OUTPUT_DIRECTIVE
    )


def build_step_latency_record(
    *,
    step: int,
    ttft_ms: float | None,
    decode_ms: float | None,
    step_results: list[ActionResult],
    settle_ms: float,
    capture_ms: float,
    total_step_ms: float,
    fast_usage: dict[str, Any],
) -> dict[str, Any]:
    """Assemble structured latency and token/cache telemetry for a fast step."""
    exec_ms_val = sum(float(r.elapsed_ms or 0.0) for r in step_results)
    prompt_tok = int(fast_usage.get("prompt_tokens") or 0)
    cached_tok = int(
        fast_usage.get("prompt_cache_hit_tokens")
        or (fast_usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        or 0
    )
    reasoning_tok_raw = extract_reasoning_tokens(fast_usage)
    reasoning_tok = reasoning_tok_raw if reasoning_tok_raw is not None else (0 if fast_usage else None)
    return {
        "step": step,
        "ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else None,
        "decode_ms": round(float(decode_ms), 1) if decode_ms is not None else None,
        "exec_ms": round(exec_ms_val, 1),
        "settle_ms": round(settle_ms, 1),
        "capture_ms": round(capture_ms, 1),
        "total_step_ms": round(total_step_ms, 1),
        "prompt_tokens": prompt_tok or None,
        "cached_tokens": cached_tok or None,
        "reasoning_tokens": reasoning_tok,
    }


def format_step_latency_log(step_latency: dict[str, Any], raw_action_text: str) -> str:
    """Format a compact `[LATENCY]` diagnostic line for console logs."""
    prompt_tok = step_latency.get("prompt_tokens") or 0
    cached_tok = step_latency.get("cached_tokens") or 0
    reasoning_tok = step_latency.get("reasoning_tokens")
    cache_part = f" cache={cached_tok}/{prompt_tok}" if prompt_tok else ""
    reason_part = f" reasoning_tokens={reasoning_tok}" if reasoning_tok is not None else ""
    ttft_str = f"{step_latency['ttft_ms']:.0f}ms" if step_latency["ttft_ms"] is not None else "-"
    dec_str = f"{step_latency['decode_ms']:.0f}ms" if step_latency["decode_ms"] is not None else "-"
    first_line = raw_action_text.splitlines()[0][:64] if raw_action_text else ""
    return (
        f"[LATENCY] step={step_latency['step']} ttft={ttft_str} decode={dec_str} "
        f"exec={step_latency['exec_ms']:.0f}ms settle={step_latency['settle_ms']:.0f}ms "
        f"cap={step_latency['capture_ms']:.0f}ms total={step_latency['total_step_ms']:.0f}ms"
        f"{cache_part}{reason_part} raw={first_line!r}"
    )
