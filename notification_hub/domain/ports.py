from abc import ABC, abstractmethod
from typing import ClassVar, Protocol

from pydantic import BaseModel

from .models import (
    Accepted,
    Claim,
    DeadReason,
    Delivery,
    DeliveryPolicy,
    Notification,
    Receipt,
)


class Channel(ABC):
    """Cómo se envía por un proveedor. El constructor lee su propia configuración."""

    name: ClassVar[str]
    recipient_schema: ClassVar[type[BaseModel]]  # datos que exige del payload
    policy: ClassVar[DeliveryPolicy] = DeliveryPolicy()

    @abstractmethod
    def send(self, delivery: Delivery) -> Receipt:
        """Lanza TransientError o PermanentError si falla."""


class DeliveryQueue(Protocol):
    def enqueue(self, notification: Notification) -> Accepted:
        """Guarda todo o nada. Si la clave de idempotencia ya existe, devuelve lo guardado."""

    def claim(self, channel: str, limit: int) -> list[Claim]:
        """Reserva entregas listas. Una reserva vencida vuelve a estar disponible."""

    def mark_delivered(self, claim: Claim, receipt: Receipt) -> None: ...

    def retry_later(self, claim: Claim, delay: float, error: str) -> None: ...

    def bury(self, claim: Claim, reason: DeadReason, error: str) -> None: ...
