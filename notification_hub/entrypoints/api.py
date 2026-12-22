import hashlib
import hmac
import logging
from collections.abc import Mapping
from dataclasses import asdict
from http import HTTPStatus
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException

from ..application.dispatcher import Dispatcher, field_errors
from ..channels import select_channels
from ..domain.errors import (
    ChannelNotAvailable,
    FieldError,
    HubError,
    IdempotencyKeyReused,
    InvalidPayload,
    InvalidRequest,
    PayloadTooLarge,
    StorageUnavailable,
    Unauthorized,
    UnknownEventType,
    UnsupportedMediaType,
)
from ..events import EVENTS
from ..infrastructure.logs import setup_logging
from ..infrastructure.mysql_queue import MySQLQueue, connect
from ..infrastructure.settings import ApiSettings, HubSettings

log = logging.getLogger(__name__)

MAX_BODY_BYTES = 64 * 1024

STATUS_BY_ERROR: dict[type[HubError], int] = {
    InvalidRequest: 400,
    Unauthorized: 401,
    PayloadTooLarge: 413,
    UnsupportedMediaType: 415,
    UnknownEventType: 422,
    ChannelNotAvailable: 422,
    InvalidPayload: 422,
    IdempotencyKeyReused: 422,
    StorageUnavailable: 503,
}
EXTRA_HEADERS: dict[type[HubError], dict[str, str]] = {
    Unauthorized: {"WWW-Authenticate": "Bearer"},
    StorageUnavailable: {"Retry-After": "5"},
}


class DispatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_type: str = Field(pattern=r"^[A-Z0-9_]{3,64}$", examples=["USER_WELCOME"])
    channels: list[str] | None = Field(
        default=None, min_length=1, max_length=10, examples=[["slack", "email"]]
    )
    payload: dict[str, Any] = Field(
        examples=[
            {
                "user_id": "12345",
                "email": "dev@example.com",
                "message": "Bienvenido a la plataforma",
            }
        ]
    )


class DeliveryResponse(BaseModel):
    delivery_id: str
    channel: str
    status: str = "queued"


class DispatchResponse(BaseModel):
    notification_id: str
    status: str = "accepted"
    deliveries: list[DeliveryResponse]


async def read_request(request: Request) -> DispatchRequest:
    """Lee el cuerpo sin pasar del límite, aunque Content-Length falte o mienta."""
    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if media_type != "application/json":
        raise UnsupportedMediaType("El cuerpo debe ser application/json.")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise PayloadTooLarge(f"El cuerpo supera {MAX_BODY_BYTES} bytes.")
    try:
        return DispatchRequest.model_validate_json(bytes(body))
    except ValidationError as error:
        raise InvalidRequest("La petición no es válida.", tuple(field_errors(error))) from None


def build_app(dispatcher: Dispatcher, api_keys: Mapping[str, str]) -> FastAPI:
    app = FastAPI(title="Notification Hub", version="1.0.0")
    bearer = HTTPBearer(auto_error=False, description="Clave del servicio que llama")

    def authenticate(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> str:
        token = credentials.credentials if credentials else ""
        digest = hashlib.sha256(token.encode()).hexdigest()
        client = None
        for name, expected in api_keys.items():  # recorre todas: el tiempo no delata cuál coincide
            if hmac.compare_digest(digest, expected):
                client = name
        if client is None:
            raise Unauthorized("Falta la clave del servicio o no es válida.")
        return client

    @app.post(
        "/v1/notifications/dispatch",
        status_code=202,
        response_model=DispatchResponse,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": DispatchRequest.model_json_schema()}},
            }
        },
    )
    def dispatch(
        # El orden importa: sin una clave válida no se lee el cuerpo.
        client: Annotated[str, Depends(authenticate)],
        request: Annotated[DispatchRequest, Depends(read_request)],
        response: Response,
        idempotency_key: Annotated[str | None, Header(pattern=r"^[\x21-\x7e]{1,255}$")] = None,
    ) -> DispatchResponse:
        accepted = dispatcher.dispatch(
            client, request.event_type, request.channels, request.payload, idempotency_key
        )
        if accepted.replayed:
            response.headers["Idempotency-Replayed"] = "true"
        log.info(
            "notification_accepted",
            extra={
                "notification_id": accepted.notification_id,
                "client": client,
                "event_type": request.event_type,
                "replayed": accepted.replayed,
            },
        )
        return DispatchResponse(
            notification_id=accepted.notification_id,
            deliveries=[
                DeliveryResponse(delivery_id=item.id, channel=item.channel)
                for item in accepted.deliveries
            ],
        )

    @app.exception_handler(HubError)
    def on_hub_error(_: Request, error: HubError) -> JSONResponse:
        return _problem(
            STATUS_BY_ERROR[type(error)],
            error.code,
            error.detail,
            error.errors,
            EXTRA_HEADERS.get(type(error)),
        )

    @app.exception_handler(RequestValidationError)
    def on_invalid_header(_: Request, error: RequestValidationError) -> JSONResponse:
        errors = tuple(
            FieldError(".".join(map(str, item["loc"])), item["msg"]) for item in error.errors()
        )
        return _problem(400, InvalidRequest.code, "La petición no es válida.", errors)

    @app.exception_handler(HTTPException)
    def on_http_error(_: Request, error: HTTPException) -> JSONResponse:
        status = HTTPStatus(error.status_code)
        return _problem(status, status.name, status.phrase, headers=error.headers)

    @app.exception_handler(Exception)
    def on_unexpected_error(_: Request, __: Exception) -> JSONResponse:
        return _problem(500, "INTERNAL_ERROR", "Ocurrió un error inesperado.")

    return app


def _problem(
    status: int,
    code: str,
    detail: str,
    errors: tuple[FieldError, ...] = (),
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """Formato de RFC 9457."""
    body: dict[str, Any] = {
        "type": "about:blank",
        "title": HTTPStatus(status).phrase,
        "status": status,
        "code": code,
        "detail": detail,
    }
    if errors:
        body["errors"] = [
            {key: value for key, value in asdict(error).items() if value is not None}
            for error in errors
        ]
    return JSONResponse(body, status, headers, media_type="application/problem+json")


def create_app() -> FastAPI:
    """Conecta las piezas reales. La usa uvicorn con --factory."""
    setup_logging()
    settings = HubSettings()
    channels = select_channels(settings.enabled_channels)
    dispatcher = Dispatcher(
        events={event.name: event for event in EVENTS},
        # Solo los esquemas: la API no necesita las credenciales de los proveedores.
        recipient_schemas={name: channel.recipient_schema for name, channel in channels.items()},
        queue=MySQLQueue(connect(settings.database_url)),
    )
    return build_app(dispatcher, ApiSettings().api_keys)
