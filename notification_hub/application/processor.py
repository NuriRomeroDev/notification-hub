import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime

from ..domain.errors import PermanentError, StorageUnavailable, TransientError
from ..domain.models import Claim, DeadReason
from ..domain.ports import Channel, DeliveryQueue
from ..domain.retry import retry_delay

log = logging.getLogger(__name__)

# Si la base falla justo después de enviar, insistir en guardar evita un envío repetido.
SAVE_RETRY_WAITS = (1, 2, 4, 8, 16)


class Processor:
    """Envía una entrega reservada y decide qué hacer con el resultado."""

    def __init__(self, channel: Channel, queue: DeliveryQueue) -> None:
        self._channel = channel
        self._queue = queue

    def process(self, claim: Claim) -> None:
        started = time.monotonic()
        outcome = self._process(claim)
        # Sin destinatario, contenido ni texto del error: pueden llevar datos personales.
        log.info(
            "delivery_processed",
            extra={
                "notification_id": claim.delivery.notification_id,
                "delivery_id": claim.delivery.id,
                "channel": claim.delivery.channel,
                "attempt": claim.attempt,
                "outcome": outcome,
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )

    def _process(self, claim: Claim) -> str:
        policy = self._channel.policy
        if claim.delivery.expires_at <= datetime.now(UTC):
            return self._bury(claim, DeadReason.EXPIRED, "Venció antes de enviarse")
        if claim.attempt > policy.max_attempts:
            # Solo pasa si los intentos previos murieron junto con su worker.
            return self._bury(claim, DeadReason.ATTEMPTS_EXHAUSTED, "El worker se detuvo al enviar")

        try:
            receipt = self._channel.send(claim.delivery)
        except PermanentError as error:
            return self._bury(claim, DeadReason.REJECTED, str(error))
        except Exception as error:
            # Lo no clasificado se trata como temporal; max_attempts lo acota.
            message = str(error) if isinstance(error, TransientError) else repr(error)
            if claim.attempt >= policy.max_attempts:
                return self._bury(claim, DeadReason.ATTEMPTS_EXHAUSTED, message)
            retry_after = error.retry_after if isinstance(error, TransientError) else None
            delay = retry_delay(policy, claim.attempt, retry_after)
            self._save(lambda: self._queue.retry_later(claim, delay, message))
            return "retry"

        self._save(lambda: self._queue.mark_delivered(claim, receipt))
        return "delivered"

    def _bury(self, claim: Claim, reason: DeadReason, error: str) -> str:
        self._save(lambda: self._queue.bury(claim, reason, error))
        return reason

    def _save(self, write: Callable[[], None]) -> None:
        for wait in SAVE_RETRY_WAITS:
            try:
                return write()
            except StorageUnavailable:
                time.sleep(wait)
        write()
