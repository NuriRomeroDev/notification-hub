import random

from .models import DeliveryPolicy

JITTER = 0.2
MAX_DELAY = 3600.0


def retry_delay(policy: DeliveryPolicy, attempt: int, retry_after: float | None = None) -> float:
    """Segundos de espera tras fallar el intento `attempt` (el primero es 1)."""
    backoff = policy.base_delay * policy.backoff_factor ** (attempt - 1)
    backoff *= random.uniform(1 - JITTER, 1 + JITTER)  # noqa: S311  no es criptografía
    return min(max(backoff, retry_after or 0), MAX_DELAY)
