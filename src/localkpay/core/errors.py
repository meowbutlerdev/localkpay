"""Agent-friendly self-recovery error helpers and exit codes."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

EXIT_OK = 0
EXIT_USAGE_ERROR = 2
EXIT_CONNECTION_ERROR = 3
EXIT_VERIFICATION_ERROR = 4


@dataclass(frozen=True)
class SelfRecoveryError:
    """Structured error containing cause, expected format/state, and a runnable recovery command."""

    cause: str
    expected: str
    recovery: str
    exit_code: int = EXIT_USAGE_ERROR
    details: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error": {
                "cause": self.cause,
                "expected": self.expected,
                "recovery": self.recovery,
                "exit_code": self.exit_code,
            },
        }
        if self.details:
            payload["error"]["details"] = self.details
        return payload

    def format_text(self) -> str:
        return (
            f"[ERROR] {self.cause}\n"
            f"  Expected : {self.expected}\n"
            f"  Recovery : {self.recovery}"
        )

    def format_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)


class DomainError(Exception):
    """Base domain invariant violation raised by core/provider logic."""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


def format_provider_error(
    provider: str,
    *,
    code: str,
    message: str,
    nicepay_code: str | None = None,
    kakaopay_method_code: str | None = None,
) -> dict[str, Any]:
    """Build a provider-compatible JSON error payload from a unified error specification."""
    if provider == "portone":
        return {"type": code, "message": message}
    if provider == "kakaopay":
        method_code = kakaopay_method_code or code
        return {
            "error_code": -780,
            "error_message": message,
            "extras": {
                "method_result_code": method_code,
                "method_result_message": message,
            },
        }
    if provider == "nicepay":
        return {"resultCode": nicepay_code or code, "resultMsg": message}
    return {"code": code, "message": message}
