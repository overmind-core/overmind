"""Hermes ToolCallGuardrailController cycle detection, adapted for persisted read receipts."""

INVALID_TOOL_RETRIES = 3
NO_PROGRESS_WARN_AFTER = 2
NO_PROGRESS_BLOCK_AFTER = 5
STALL_GUARD_IDENTICAL_CALL_THRESHOLD = 3
_STALL_GUARD_MAX_CYCLE_PERIOD = 4


def detect_identical_cycle(history) -> tuple[int, int] | None:
    """Detect a repeating identical-call cycle ending at the latest observed call.

    Returns ``(period, laps)`` for the smallest period 1..max whose trailing laps
    (identical signature AND result per position) reach the notice threshold, else None.
    """
    for period in range(1, _STALL_GUARD_MAX_CYCLE_PERIOD + 1):
        if len(history) < period * STALL_GUARD_IDENTICAL_CALL_THRESHOLD:
            continue
        laps = 1
        # Count how many consecutive trailing laps equal the final lap.
        while True:
            base = len(history) - period * (laps + 1)
            if base < 0:
                break
            lap_equal = all(
                history[base + i][:2] == history[len(history) - period + i][:2]
                for i in range(period)
            )
            if not lap_equal:
                break
            laps += 1
        if laps >= STALL_GUARD_IDENTICAL_CALL_THRESHOLD:
            return period, laps
    return None


def failure_streak(previous, tool, signature, previous_exact):
    same_tool = previous.get("tool") == tool
    exact = previous_exact + 1
    consecutive = previous.get("consecutive", 0) + 1 if same_tool else 1
    return {
        "tool": tool,
        "signature": signature,
        "exact": exact,
        "consecutive": consecutive,
        "warn": exact >= 2 or consecutive >= 3,
        "halt": exact >= 5 or consecutive >= 8,
    }
