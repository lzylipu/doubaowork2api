from __future__ import annotations

from typing import Any


class GatewayError(Exception):
    status_code = 502
    error_type = "upstream_error"
    code = "upstream_error"
    retry_after: int | None = None

    def __init__(self, message: str, *, code: str | None = None,
                 retry_after: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        if retry_after is not None:
            self.retry_after = max(1, int(retry_after))

    def as_openai(self) -> dict[str, Any]:
        return {
            "error": {
                "message": self.message,
                "type": self.error_type,
                "param": None,
                "code": self.code,
            }
        }


class AuthenticationError(GatewayError):
    status_code = 401
    error_type = "authentication_error"
    code = "invalid_api_key"


class NoAvailableAccountError(GatewayError):
    status_code = 503
    error_type = "service_unavailable"
    code = "no_available_account"


class AccountBusyError(NoAvailableAccountError):
    status_code = 429
    error_type = "rate_limit_error"
    code = "account_concurrency_limit"
    retry_after = 10


class UnknownModelError(GatewayError):
    status_code = 400
    error_type = "invalid_request_error"
    code = "unknown_model"

    def __init__(self, model: str) -> None:
        super().__init__(
            f"Unknown model: {model}. Use GET /v1/models for the supported catalog."
        )


class ModelNotAllowedError(GatewayError):
    status_code = 403
    error_type = "invalid_request_error"
    code = "model_not_allowed"

    def __init__(self) -> None:
        super().__init__("此 API Key 无权调用该模型。")


class UpstreamAuthError(GatewayError):
    status_code = 401
    error_type = "upstream_authentication_error"
    code = "upstream_auth_expired"


class UpstreamRateLimitError(GatewayError):
    status_code = 429
    error_type = "rate_limit_error"
    code = "upstream_rate_limited"
    retry_after = 30


class UpstreamChallengeError(GatewayError):
    # The upstream may wrap a risk-control verify decision in 710022004, a
    # 403/412, or even a generic STREAM_ERROR code such as 710020702. The
    # authoritative signal is extra.decision (type="verify"), not the outer
    # code, so this error also carries the scene/log id for diagnostics.
    status_code = 429
    error_type = "rate_limit_error"
    code = "upstream_challenge"
    retry_after = 15

    def __init__(self, message: str, *, code: str | None = None,
                 retry_after: int | None = None,
                 verify_scene: str = "", decision_from: str = "",
                 log_id: str = "", from_decision: bool = False) -> None:
        super().__init__(message, code=code, retry_after=retry_after)
        self.verify_scene = verify_scene
        self.decision_from = decision_from
        self.log_id = log_id
        # True when this error came from a parsed extra.decision verify block
        # (authoritative risk-control signal), as opposed to a bare outer error
        # code such as 710022004 that may still be worth a same-account retry.
        self.from_decision = from_decision


class UpstreamError(GatewayError):
    def __init__(self, message: str, *, code: str | None = None,
                 retry_after: int | None = None,
                 upstream_message: str = "", is_replay: bool = False,
                 is_retryable: bool | None = None,
                 log_id: str = "") -> None:
        super().__init__(message, code=code, retry_after=retry_after)
        self.upstream_message = upstream_message
        self.is_replay = is_replay
        self.is_retryable = is_retryable
        self.log_id = log_id


class UpstreamReplayError(UpstreamError):
    """Upstream rejected a request as a replay of an existing local id."""
    status_code = 502
    error_type = "upstream_error"
    code = "upstream_replay"
