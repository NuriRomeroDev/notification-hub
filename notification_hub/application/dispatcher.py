import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import uuid7

from pydantic import BaseModel, ValidationError

from ..domain.errors import ChannelNotAvailable, FieldError, InvalidPayload, UnknownEventType
from ..domain.models import Accepted, Delivery, EventDefinition, Notification
from ..domain.ports import DeliveryQueue


class Dispatcher:
    """Convierte un evento en una entrega por canal y la guarda. No envía nada."""

    def __init__(
        self,
        events: Mapping[str, EventDefinition[Any]],
        recipient_schemas: Mapping[str, type[BaseModel]],
        queue: DeliveryQueue,
    ) -> None:
        self._events = events
        self._recipient_schemas = recipient_schemas
        self._queue = queue

    def dispatch(
        self,
        client: str,
        event_type: str,
        channels: Sequence[str] | None,
        payload: dict[str, Any],
        idempotency_key: str | None = None,
    ) -> Accepted:
        event = self._events.get(event_type)
        if event is None:
            raise UnknownEventType(f"El evento {event_type} no está registrado.")

        names = tuple(dict.fromkeys(channels or event.default_channels))
        if missing := [name for name in names if name not in self._recipient_schemas]:
            raise ChannelNotAvailable(f"Canales no disponibles: {', '.join(missing)}.")

        data, recipients = self._validate(event, names, payload)
        content = event.render(data)
        notification_id = str(uuid7())
        expires_at = datetime.now(UTC) + event.ttl
        return self._queue.enqueue(
            Notification(
                id=notification_id,
                client=client,
                event_type=event_type,
                idempotency_key=idempotency_key,
                request_hash=_fingerprint(event_type, names, payload),
                deliveries=tuple(
                    Delivery(
                        id=str(uuid7()),
                        notification_id=notification_id,
                        event_type=event_type,
                        channel=name,
                        recipient=recipients[name],
                        content=content,
                        expires_at=expires_at,
                    )
                    for name in names
                ),
            )
        )

    def _validate(
        self, event: EventDefinition[Any], names: Sequence[str], payload: dict[str, Any]
    ) -> tuple[BaseModel, dict[str, dict[str, Any]]]:
        """Revisa el evento y todos los canales antes de fallar, para informar todo junto."""
        errors: list[FieldError] = []
        data: BaseModel | None = None
        try:
            data = event.payload_schema.model_validate(payload)
        except ValidationError as error:
            errors += field_errors(error, "payload")

        recipients: dict[str, dict[str, Any]] = {}
        for name in names:
            try:
                recipient = self._recipient_schemas[name].model_validate(payload)
                recipients[name] = recipient.model_dump(mode="json")
            except ValidationError as error:
                errors += field_errors(error, "payload", name)

        if data is None or errors:
            raise InvalidPayload(
                "El payload no cumple lo que exigen el evento o sus canales.", tuple(errors)
            )
        return data, recipients


def field_errors(
    error: ValidationError, prefix: str = "", channel: str | None = None
) -> list[FieldError]:
    return [
        FieldError(
            ".".join(str(part) for part in (prefix, *item["loc"]) if part != ""),
            item["msg"],
            channel,
        )
        for item in error.errors(include_url=False, include_input=False)
    ]


def _fingerprint(event_type: str, channels: Sequence[str], payload: dict[str, Any]) -> bytes:
    canonical = json.dumps([event_type, sorted(channels), payload], sort_keys=True)
    return hashlib.sha256(canonical.encode()).digest()
