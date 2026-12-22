from datetime import timedelta

from pydantic import BaseModel, HttpUrl

from ..domain.models import Content, EventDefinition


class PasswordResetPayload(BaseModel):
    reset_url: HttpUrl


PASSWORD_RESET = EventDefinition(
    name="PASSWORD_RESET",
    payload_schema=PasswordResetPayload,
    default_channels=("email",),
    ttl=timedelta(minutes=15),
    render=lambda payload: Content(
        title="Restablece tu contraseña",
        body=f"Abre este enlace para elegir una contraseña nueva:\n{payload.reset_url}",
    ),
)
