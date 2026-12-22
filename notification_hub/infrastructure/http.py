from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from ..domain.errors import PermanentError, TransientError

_client = httpx.Client(timeout=10, follow_redirects=False)


def post_json(url: str, body: dict[str, Any]) -> Any:
    """Envía JSON y traduce los fallos. Devuelve el JSON de la respuesta, o su texto."""
    try:
        response = _client.post(url, json=body)
    except httpx.TransportError as error:
        # Solo el tipo: el mensaje podría incluir la URL, que es un secreto.
        raise TransientError(type(error).__name__) from None

    if response.is_success:
        try:
            return response.json()
        except ValueError:  # ya se envió: una respuesta rara no debe causar un reintento
            return response.text

    message = f"HTTP {response.status_code}: {response.text[:200]}"
    if response.status_code in (408, 429) or response.is_server_error:
        raise TransientError(message, _retry_after(response.headers.get("retry-after")))
    raise PermanentError(message)


def _retry_after(value: str | None) -> float | None:
    """La cabecera admite segundos o una fecha HTTP."""
    if value is None:
        return None
    if value.isdecimal():
        return float(value)
    try:
        return (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
    except ValueError, TypeError:
        return None
