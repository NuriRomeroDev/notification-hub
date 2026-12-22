from dataclasses import dataclass


class TransientError(Exception):
    """El envío falló, pero puede funcionar más tarde."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PermanentError(Exception):
    """El envío falló y repetirlo no lo arregla."""


@dataclass(frozen=True)
class FieldError:
    path: str
    message: str
    channel: str | None = None


class HubError(Exception):
    """Error que se informa a quien llama. `code` es parte del contrato de la API."""

    code: str

    def __init__(self, detail: str, errors: tuple[FieldError, ...] = ()) -> None:
        super().__init__(detail)
        self.detail = detail
        self.errors = errors


class InvalidRequest(HubError):
    code = "INVALID_REQUEST"


class Unauthorized(HubError):
    code = "UNAUTHORIZED"


class PayloadTooLarge(HubError):
    code = "PAYLOAD_TOO_LARGE"


class UnsupportedMediaType(HubError):
    code = "UNSUPPORTED_MEDIA_TYPE"


class UnknownEventType(HubError):
    code = "UNKNOWN_EVENT_TYPE"


class ChannelNotAvailable(HubError):
    code = "CHANNEL_NOT_AVAILABLE"


class InvalidPayload(HubError):
    code = "INVALID_PAYLOAD"


class IdempotencyKeyReused(HubError):
    code = "IDEMPOTENCY_KEY_REUSED"


class StorageUnavailable(HubError):
    code = "STORAGE_UNAVAILABLE"
