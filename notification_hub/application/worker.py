import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from ..domain.errors import StorageUnavailable
from ..domain.models import Claim
from ..domain.ports import Channel, DeliveryQueue
from .processor import Processor

log = logging.getLogger(__name__)

IDLE_WAIT = 0.5


class TokenBucket:
    """Ritmo máximo de un canal. Lo usa un solo hilo, así que no lleva bloqueo."""

    def __init__(self, per_second: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._rate = per_second
        self._capacity = max(per_second, 1)
        self._tokens = self._capacity
        self._clock = clock
        self._updated = clock()

    def available(self) -> int:
        now = self._clock()
        self._tokens = min(self._capacity, self._tokens + (now - self._updated) * self._rate)
        self._updated = now
        return int(self._tokens)

    def consume(self, amount: int) -> None:
        self._tokens -= amount

    def wait_time(self) -> float:
        return max(0.0, (1 - self._tokens) / self._rate)


class ChannelWorker:
    """Atiende un canal. Nunca reserva más entregas de las que puede enviar ya."""

    # shortcut: el ritmo se cuenta por proceso; usar un contador compartido
    # antes de correr más de un worker para el mismo canal.

    def __init__(self, channel: Channel, queue: DeliveryQueue, stop: threading.Event) -> None:
        self._name = channel.name
        self._concurrency = channel.policy.concurrency
        self._slots = threading.Semaphore(self._concurrency)
        self._bucket = TokenBucket(channel.policy.max_per_second)
        self._processor = Processor(channel, queue)
        self._queue = queue
        self._stop = stop

    def run(self) -> None:
        with ThreadPoolExecutor(self._concurrency, thread_name_prefix=self._name) as pool:
            while not self._stop.is_set():
                self.poll(pool)

    def poll(self, pool: ThreadPoolExecutor) -> None:
        """Una vuelta: toma lo que cabe, lo reparte y espera si no había trabajo."""
        if not self._slots.acquire(timeout=IDLE_WAIT):
            return
        slots = 1
        while slots < self._concurrency and self._slots.acquire(blocking=False):
            slots += 1

        limit = min(slots, self._bucket.available())
        claims = self._claim(limit) if limit else []
        self._bucket.consume(len(claims))
        if slots > len(claims):
            self._slots.release(slots - len(claims))
        for claim in claims:
            pool.submit(self._process, claim)
        if not claims:
            self._stop.wait(IDLE_WAIT if limit else self._bucket.wait_time())

    def _claim(self, limit: int) -> list[Claim]:
        try:
            return self._queue.claim(self._name, limit)
        except StorageUnavailable:
            log.error("storage_unavailable", extra={"channel": self._name})
            return []

    def _process(self, claim: Claim) -> None:
        try:
            self._processor.process(claim)
        except Exception:
            # No se pudo guardar el resultado: la reserva vence y otro worker la retoma.
            log.exception("delivery_result_not_saved", extra={"delivery_id": claim.delivery.id})
        finally:
            self._slots.release()
