import smtplib
import ssl
from contextlib import suppress
from email.message import EmailMessage
from email.utils import localtime

from pydantic import BaseModel, EmailStr, SecretStr

from ..domain.errors import PermanentError, TransientError
from ..domain.models import Delivery, Receipt
from ..domain.ports import Channel
from ..infrastructure.settings import Settings


class SmtpSettings(Settings):
    smtp_host: str
    smtp_from: EmailStr
    smtp_port: int = 587
    smtp_starttls: bool = True
    smtp_user: str | None = None
    smtp_password: SecretStr = SecretStr("")


class EmailRecipient(BaseModel):
    email: EmailStr


class EmailChannel(Channel):
    name = "email"
    recipient_schema = EmailRecipient

    def __init__(self) -> None:
        self._settings = SmtpSettings()

    def send(self, delivery: Delivery) -> Receipt:
        message = self._build(delivery)
        try:
            self._deliver(message)
        except smtplib.SMTPRecipientsRefused as error:
            code, _ = next(iter(error.recipients.values()))
            raise _classify(code) from error
        except smtplib.SMTPResponseException as error:
            raise _classify(error.smtp_code) from error
        except smtplib.SMTPNotSupportedError as error:
            raise PermanentError(str(error)) from error
        except OSError as error:  # red, timeout y el resto de errores de smtplib
            raise TransientError(type(error).__name__) from error
        return Receipt(provider_id=message["Message-ID"])

    def _build(self, delivery: Delivery) -> EmailMessage:
        message = EmailMessage()
        message["From"] = self._settings.smtp_from
        message["To"] = delivery.recipient["email"]
        message["Subject"] = " ".join(delivery.content.title.split())  # sin saltos de línea
        message["Date"] = localtime()
        # Fijo por entrega: si se envía dos veces, el buzón puede reconocer el duplicado.
        message["Message-ID"] = f"<{delivery.id}@{self._settings.smtp_from.split('@')[1]}>"
        message.set_content(delivery.content.body)  # texto plano: el payload no inyecta HTML
        return message

    def _deliver(self, message: EmailMessage) -> None:
        settings = self._settings
        smtp = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10)
        try:
            if settings.smtp_starttls:
                smtp.starttls(context=ssl.create_default_context())
            if settings.smtp_user:
                smtp.login(settings.smtp_user, settings.smtp_password.get_secret_value())
            smtp.send_message(message)
            with suppress(smtplib.SMTPException):  # ya se envió: fallar aquí lo repetiría
                smtp.quit()
        finally:
            smtp.close()


def _classify(code: int) -> TransientError | PermanentError:
    message = f"SMTP {code}"  # sin el texto del servidor, que suele repetir la dirección
    return TransientError(message) if 400 <= code < 500 else PermanentError(message)
