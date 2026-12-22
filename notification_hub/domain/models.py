from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel


@dataclass(frozen=True)
class Content:
    title: str
    body: str


@dataclass(frozen=True)
class EventDefinition[P: BaseModel]:
    """Qué dice un evento y por dónde va si la petición no indica canales."""

    name: str
    payload_schema: type[P]
    default_channels: tuple[str, ...]
    ttl: timedelta
    render: Callable[[P], Content]


@dataclass(frozen=True)
class DeliveryPolicy:
    """Con 5 intentos, las esperas son 10 s, 40 s, 160 s y 640 s."""

    max_per_second: float = 10
    concurrency: int = 4
    max_attempts: int = 5
    base_delay: float = 10
    backoff_factor: float = 4


@dataclass(frozen=True)
class Delivery:
    """Un mensaje listo para enviar por un canal."""

    id: str
    notification_id: str
    event_type: str
    channel: str
    recipient: dict[str, Any]
    content: Content
    expires_at: datetime


@dataclass(frozen=True)
class Notification:
    """Una petición aceptada, con una entrega por canal."""

    id: str
    client: str
    event_type: str
    idempotency_key: str | None
    request_hash: bytes
    deliveries: tuple[Delivery, ...]


@dataclass(frozen=True)
class AcceptedDelivery:
    id: str
    channel: str


@dataclass(frozen=True)
class Accepted:
    notification_id: str
    deliveries: tuple[AcceptedDelivery, ...]
    replayed: bool = False


@dataclass(frozen=True)
class Claim:
    """Una entrega reservada por un worker. `attempt` ya incluye el intento actual."""

    delivery: Delivery
    attempt: int
    lease_id: str


@dataclass(frozen=True)
class Receipt:
    provider_id: str | None = None


class DeadReason(StrEnum):
    REJECTED = "REJECTED"
    ATTEMPTS_EXHAUSTED = "ATTEMPTS_EXHAUSTED"
    EXPIRED = "EXPIRED"
