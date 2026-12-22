from datetime import timedelta

from pydantic import BaseModel, Field

from ..domain.models import Content, EventDefinition


class UserWelcomePayload(BaseModel):
    user_id: str
    message: str = Field(min_length=1)


USER_WELCOME = EventDefinition(
    name="USER_WELCOME",
    payload_schema=UserWelcomePayload,
    default_channels=("email",),
    ttl=timedelta(hours=24),
    render=lambda payload: Content(title="Te damos la bienvenida", body=payload.message),
)
