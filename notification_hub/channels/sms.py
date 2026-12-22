import logging
from typing import Annotated

from pydantic import BaseModel, StringConstraints

from ..domain.models import Delivery, Receipt
from ..domain.ports import Channel

log = logging.getLogger(__name__)


class SmsRecipient(BaseModel):
    phone: Annotated[str, StringConstraints(pattern=r"^\+[1-9][0-9]{7,14}$")]  # formato E.164


class SmsChannel(Channel):
    """Simulado: registra el envío en lugar de llamar a un proveedor."""

    name = "sms"
    recipient_schema = SmsRecipient

    def send(self, delivery: Delivery) -> Receipt:
        log.info("sms_simulated", extra={"delivery_id": delivery.id})
        return Receipt(provider_id=f"simulated-{delivery.id}")
