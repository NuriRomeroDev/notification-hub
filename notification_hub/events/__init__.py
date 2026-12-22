from typing import Any

from ..domain.models import EventDefinition
from .password_reset import PASSWORD_RESET
from .user_welcome import USER_WELCOME

# Para agregar un evento: crea su archivo y añade su definición aquí.
EVENTS: tuple[EventDefinition[Any], ...] = (USER_WELCOME, PASSWORD_RESET)
