from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Lee variables de entorno. Si falta una, el error la nombra sin mostrar valores."""

    model_config = SettingsConfigDict(hide_input_in_errors=True)


class HubSettings(Settings):
    database_url: str
    enabled_channels: tuple[str, ...] = ("slack", "email", "sms")


class ApiSettings(Settings):
    api_keys: dict[str, str]  # servicio -> SHA-256 de su clave, en hexadecimal
