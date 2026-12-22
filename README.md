# Notification Hub

Microservicio que recibe eventos en un solo endpoint y los envía por Slack, email, SMS u otros canales. Así, los servicios internos no tienen que integrarse con cada proveedor.

Está hecho con Python 3.14, FastAPI y MySQL 8.4. El diseño, sus razones y el contrato completo están en el [Tech Spec](docs/TECH_SPEC.md) ([PDF](docs/TECH_SPEC.pdf)), que también indica [dónde se cumple cada punto del reto](docs/TECH_SPEC.md#guía-de-lectura).

**Contenido:** [Cómo funciona](#cómo-funciona) · [Ejecutar](#ejecutar) · [Usar la API](#usar-la-api) · [Probar un fallo](#probar-un-fallo) · [Pruebas](#pruebas) · [Agregar un canal](#agregar-un-canal) · [Agregar un evento](#agregar-un-evento) · [Configuración](#configuración) · [Estructura](#estructura) · [Rendimiento](#rendimiento) · [Límites](#límites)

## Cómo funciona

```mermaid
flowchart LR
    S["Servicio interno"] -->|"POST /v1/notifications/dispatch"| A["API"]
    A -->|"guarda una entrega por canal"| M[("MySQL")]
    M --> W["Worker"]
    W --> C1["Slack"]
    W --> C2["Email"]
    W --> C3["SMS simulado"]
```

La API valida el evento, lo guarda y responde `202` sin esperar a los proveedores. El worker envía cada entrega por separado: si Slack falla, el email sale igual. Los fallos temporales se reintentan, y los definitivos quedan en una cola de mensajes muertos (DLQ).

## Ejecutar

Necesitas Docker con Compose 2.24 o posterior. No hacen falta cuentas externas ni configuración: Slack y el correo se simulan en local.

```bash
docker compose up --build -d
```

La primera vez tarda más, porque descarga las imágenes. Cuando termine, espera unos segundos y envía el ejemplo del reto:

```bash
curl -i http://localhost:8000/v1/notifications/dispatch \
  -H 'Authorization: Bearer clave-de-desarrollo' \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: user-12345-welcome' \
  -d '{
    "event_type": "USER_WELCOME",
    "channels": ["slack", "email"],
    "payload": {
      "user_id": "12345",
      "email": "dev@example.com",
      "message": "Bienvenido a la plataforma"
    }
  }'
```

La respuesta es `202` y un momento después llegan los mensajes:

| Qué ver | Dónde |
| --- | --- |
| Correo recibido | http://localhost:8025 |
| Mensaje en Slack | `docker compose logs slack-mock` |
| Resultado de cada envío | `docker compose logs worker` |

Si repites el mismo `curl`, recibes la misma respuesta con la cabecera `Idempotency-Replayed: true` y no se envía nada más.

**Si el puerto 8000 está ocupado**, inicia con `API_PORT=8001 docker compose up --build -d` y cambia 8000 por 8001 en los ejemplos.

Para detenerlo:

```bash
docker compose down      # conserva los datos
docker compose down -v   # borra también la base de datos
```

## Usar la API

El único endpoint es `POST /v1/notifications/dispatch`. Con el servicio en marcha, su documentación interactiva está en http://localhost:8000/docs.

| Campo | Obligatorio | Descripción |
| --- | --- | --- |
| `event_type` | Sí | Evento registrado, por ejemplo `USER_WELCOME` |
| `channels` | No | Canales de destino. Si se omite, se usan los del evento |
| `payload` | Sí | Datos que piden el evento y cada canal |
| `Authorization` (cabecera) | Sí | `Bearer` y la clave del servicio que llama |
| `Idempotency-Key` (cabecera) | No, recomendada | Identifica la petición para poder repetirla sin duplicar |

Lo que debe llevar `payload`:

| Evento o canal | Datos |
| --- | --- |
| Evento `USER_WELCOME` | `user_id` y `message` |
| Evento `PASSWORD_RESET` | `reset_url` |
| Canal `email` | `email` |
| Canal `sms` | `phone` en formato internacional, como `+525512345678` |
| Canal `slack` | Nada: el destino lo define el webhook configurado |

Los dos eventos usan `email` si no se indica `channels`.

Respuesta `202`. Significa que el evento quedó guardado, no que el mensaje ya llegó:

```json
{
  "notification_id": "0197f3a2-6c1e-7d40-9b1a-3f5e2c7a8d11",
  "status": "accepted",
  "deliveries": [
    { "delivery_id": "0197f3a2-6c1f-7a02-8c55-1d2e3f4a5b6c", "channel": "slack", "status": "queued" },
    { "delivery_id": "0197f3a2-6c1f-7b13-a0d4-6b7c8d9e0f12", "channel": "email", "status": "queued" }
  ]
}
```

Si algo no es válido, se rechaza la petición completa y el error dice qué corregir. Por ejemplo, al pedir `email` sin la dirección:

```json
{
  "type": "about:blank",
  "title": "Unprocessable Content",
  "status": 422,
  "code": "INVALID_PAYLOAD",
  "detail": "El payload no cumple lo que exigen el evento o sus canales.",
  "errors": [
    { "path": "payload.email", "message": "Field required", "channel": "email" }
  ]
}
```

La lista de códigos está en [Errores](docs/TECH_SPEC.md#errores).

### Idempotencia

- **Al recibir:** con `Idempotency-Key`, repetir una petición durante 24 horas nunca crea otra notificación, aunque lleguen varias a la vez. La misma clave con otro contenido responde `422`.
- **Al enviar:** cada entrega se envía al menos una vez. Puede repetirse si el worker cae justo después de enviar, o si el proveedor recibe el mensaje pero su respuesta se pierde. El Tech Spec explica [por qué y cómo se reduce](docs/TECH_SPEC.md#al-menos-una-vez-no-exactamente-una-vez).

## Probar un fallo

El simulador de Slack responde con el código que pongas entre corchetes. Con `[404]` la entrega va directo a la DLQ; con `[503]` se reintenta.

```bash
curl http://localhost:8000/v1/notifications/dispatch \
  -H 'Authorization: Bearer clave-de-desarrollo' -H 'Content-Type: application/json' \
  -d '{"event_type": "USER_WELCOME", "channels": ["slack"],
       "payload": {"user_id": "1", "message": "Prueba [404]"}}'

# Ver las entregas muertas y su motivo
docker compose exec worker python -m notification_hub.entrypoints.dlq list

# Devolverlas a la cola
docker compose exec worker python -m notification_hub.entrypoints.dlq replay --all
```

Esta entrega de prueba volverá a la DLQ, porque el `[404]` va en su texto. En un caso real se reprocesa después de corregir la causa.

## Pruebas

```bash
docker compose run --build --rm tests
```

Son 134 pruebas unitarias, de integración y de extensibilidad, y usan un MySQL aparte. La ejecución falla si la cobertura baja de 100 %, con ramas incluidas. Al terminar, `docker compose --profile tests rm -sf mysql-tests` quita ese MySQL.

Sin Docker, con [uv](https://docs.astral.sh/uv/) y Python 3.14:

```bash
uv sync
uv run pytest tests/unit                          # sin base de datos
uv run ruff check . && uv run mypy                # estilo y tipos
TEST_DATABASE_URL=mysql+pymysql://usuario:clave@host/base uv run pytest --cov
```

La última línea borra y vuelve a crear las tablas de esa base: usa una vacía.

## Agregar un canal

1. Crea `notification_hub/channels/telegram.py`:

   ```python
   from pydantic import BaseModel, SecretStr

   from ..domain.models import Delivery, Receipt
   from ..domain.ports import Channel
   from ..infrastructure.http import post_json
   from ..infrastructure.settings import Settings


   class TelegramSettings(Settings):
       telegram_bot_token: SecretStr


   class TelegramRecipient(BaseModel):
       telegram_chat_id: str


   class TelegramChannel(Channel):
       name = "telegram"
       recipient_schema = TelegramRecipient

       def __init__(self) -> None:
           token = TelegramSettings().telegram_bot_token.get_secret_value()
           self._url = f"https://api.telegram.org/bot{token}/sendMessage"

       def send(self, delivery: Delivery) -> Receipt:
           content = delivery.content
           reply = post_json(
               self._url,
               {
                   "chat_id": delivery.recipient["telegram_chat_id"],
                   "text": f"{content.title}\n\n{content.body}",
               },
           )
           return Receipt(provider_id=str(reply["result"]["message_id"]))
   ```

2. Añade `TelegramChannel` a `CHANNELS` en `notification_hub/channels/__init__.py`.
3. En `.env`, define `TELEGRAM_BOT_TOKEN` y `ENABLED_CHANNELS`, con `"telegram"` en la lista.

No se toca el controlador, el ruteo ni el worker: la validación, los reintentos, el límite de envío y la DLQ ya funcionan para el canal nuevo.

## Agregar un evento

1. Crea su archivo en `notification_hub/events/`, con sus datos, su texto, sus canales por defecto y su vigencia. [`user_welcome.py`](notification_hub/events/user_welcome.py) sirve de modelo.
2. Añade su definición a `EVENTS` en `notification_hub/events/__init__.py`.

La prueba [`tests/extensibility/`](tests/extensibility/test_new_channel_and_event.py) agrega un canal y un evento desde fuera, sin tocar el resto del código.

## Configuración

Los valores de [`.env.example`](.env.example) bastan para probar en local. Para cambiar alguno, crea un archivo `.env` solo con las variables que quieras reemplazar y repite `docker compose up --build -d`.

| Variable | Para qué sirve |
| --- | --- |
| `API_PORT` | Puerto local de la API; 8000 por defecto |
| `API_KEYS` | Servicios autorizados y el SHA-256 de su clave |
| `ENABLED_CHANNELS` | Canales activos, por ejemplo `["slack", "email"]` |
| `SLACK_WEBHOOK_URL` | Webhook de Slack |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM` | Servidor de correo y remitente |
| `SMTP_STARTTLS`, `SMTP_USER`, `SMTP_PASSWORD` | Cifrado y acceso al servidor de correo |
| `MYSQL_PASSWORD` | Clave de MySQL. Se fija al crear la base: para cambiarla, borra antes los datos con `docker compose down -v` |

Cada servicio que llama tiene su propia clave, y en la configuración solo va su hash. Este comando crea una:

```bash
python3 dev/new_key.py billing
```

## Estructura

```text
notification_hub/
  domain/          modelos, errores, interfaces y cálculo de esperas
  application/     despachador (recibe) y procesador (envía, reintenta o descarta)
  channels/        un archivo por canal
  events/          un archivo por evento
  infrastructure/  cola en MySQL, envío HTTP, configuración y registros
  entrypoints/     API, worker y comando de la DLQ
tests/             unitarias, de integración y de extensibilidad
docs/              Tech Spec
dev/               simulador de Slack, prueba de carga y creación de claves
schema.sql         tablas
compose.yaml       servicios para ejecutar en local
```

`tests/unit/test_architecture.py` comprueba que las dependencias apunten hacia `domain`. El porqué está en el Tech Spec: [la arquitectura](docs/TECH_SPEC.md#dos-procesos-y-un-núcleo-independiente) y [el código, archivo por archivo](docs/TECH_SPEC.md#6-el-código-y-sus-razones).

## Rendimiento

| Ritmo | Procesos de API | p50 | p95 | p99 |
| --- | --- | --- | --- | --- |
| 100 por segundo | 1 | 7.7 ms | 10.5 ms | 16.8 ms |
| 300 por segundo | 3 | 12.8 ms | 25.2 ms | 145.3 ms |

Todas las respuestas fueron `202`. Con un solo proceso, 300 por segundo lo satura y la latencia sube a segundos. Se midió sin contenedores en una máquina de 4 CPU que también corría MySQL, el worker y el generador de carga. Para repetirlo:

```bash
uv run python dev/load_test.py --rate 100 --seconds 30
```

## Límites

Es una prueba de concepto: el SMS es simulado y no hay permisos ni cuotas por servicio. El Tech Spec detalla [qué haría falta en producción](docs/TECH_SPEC.md#11-límites-de-la-prueba-de-concepto).
