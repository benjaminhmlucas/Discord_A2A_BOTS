import math
import re
from collections.abc import Awaitable, Callable
from typing import TypeAlias


Provider: TypeAlias = Callable[[str, bool], Awaitable[str]]

REASONS = frozenset({"usage_limited", "rate_limited", "timeout", "provider_error", "bot_offline"})
LIMIT_TYPES = frozenset(
    {
        "five_hour",
        "seven_day",
        "seven_day_opus",
        "seven_day_sonnet",
        "overage",
        "per_minute",
        "per_day",
        "prepaid_credit",
        "unknown",
    }
)
MAX_RESET = 2**37


def reset_time(value: object) -> int | None:
    if not isinstance(value, int | float) or isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    value = int(value)
    if not 0 < value < MAX_RESET:
        return None
    return value


class ProviderError(RuntimeError):
    def __init__(
        self,
        code: str,
        reason: str = "provider_error",
        limit_type: str | None = None,
        resets_at: int | None = None,
    ):
        if not re.fullmatch(
            r"(?:GeminiHTTP[1-5][0-9]{2}|GeminiEmptyContent|CodexExit-?[0-9]{1,10}|"
            r"ClaudeExit-?[0-9]{1,10}|ClaudeBackendError|ClaudeOutputInvalid|"
            r"EmptyCodexResponse|EmptyClaudeResponse)",
            code,
        ):
            raise ValueError("Invalid provider error code")
        if reason not in REASONS or (limit_type is not None and limit_type not in LIMIT_TYPES):
            raise ValueError("Invalid provider failure reason")
        if resets_at is not None and (type(resets_at) is not int or reset_time(resets_at) is None):
            raise ValueError("Invalid provider reset time")
        self.code = code
        self.reason = reason
        self.limit_type = limit_type
        self.resets_at = resets_at
        super().__init__(code)
