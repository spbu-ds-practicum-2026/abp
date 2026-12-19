"""Consensus arithmetic. Work is measured in expected hashes with 32 fractional bits."""

TARGET_SECONDS = 5
SCALE = 1 << 32
MAX_WORK = (1 << 256) * SCALE
WINDOW_SECONDS = 20 * TARGET_SECONDS


def retarget(work: int, elapsed: int) -> int:
    # Approximate exp((target - elapsed) / window) with integer arithmetic.
    # Limit a single long pause to a twofold reduction.
    error = TARGET_SECONDS - elapsed
    adjusted = work * (2 * WINDOW_SECONDS + error) // (2 * WINDOW_SECONDS - error)
    return min(MAX_WORK, max(SCALE, work // 2, adjusted))
