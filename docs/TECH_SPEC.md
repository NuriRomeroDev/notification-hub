# Tech Spec: Notification Hub

22 de diciembre de 2026 · Nuri

## Resumen

Notification Hub es un microservicio con un solo endpoint, `POST /v1/notifications/dispatch`. Valida el evento, lo guarda en MySQL y responde `202 Accepted`. Un worker separado envía después cada notificación por su canal.

Tres decisiones sostienen el diseño:

- **Una entrega independiente por canal.** Si Slack falla, solo se reintenta Slack; el email no se envía dos veces por esa causa.
- **MySQL como almacén y como cola.** La petición y todas sus entregas se guardan en una sola transacción: se acepta todo o nada.
- **Canales y eventos como módulos registrados.** Agregar Telegram es un archivo nuevo y una línea en el registro. El controlador, el ruteo y los reintentos no cambian.

**Dentro del alcance:** recepción, validación, ruteo, envío, reintentos, límites de envío y cola de mensajes muertos (DLQ).

**Fuera del alcance:** preferencias de usuario, editor de plantillas, campañas masivas y panel de administración.

**Supuestos:** quienes llaman son servicios internos, el pico es de unos 100 eventos por segundo y una demora de segundos es aceptable. El reto no da cifras de volumen; si el pico real es mucho mayor, cambia la decisión sobre la cola.

### Objetivos de calidad

| Objetivo | Qué significa aquí | Cómo se comprueba |
| --- | --- | --- |
| Extensible | Agregar un canal o un evento no modifica el núcleo | `tests/extensibility/` |
| Confiable | Lo aceptado no se pierde, y repetir una petición con su clave no la duplica | `tests/integration/` |
| Rápido | Responder con un p95 menor a 50 ms a 100 peticiones por segundo | [Sección 8](#8-rendimiento) |
| Seguro | Toda petición se autentica y los registros no llevan secretos ni datos personales | [Sección 7](#7-seguridad) |

## Guía de lectura

Las secciones 1 a 5 siguen el orden y los nombres de lo que pide el reto; las demás lo respaldan. Con poco tiempo, conviene leer el Resumen y las secciones 2 y 4.

| Lo que pide el reto | Dónde está |
| --- | --- |
| Overview y arquitectura, con diagramas | [Sección 1](#1-overview-y-arquitectura): componentes y secuencia. El diagrama de estados está en la sección 5 |
| Justificación de decisiones (trade-offs) | [Sección 2](#2-justificación-de-decisiones-trade-offs) |
| Contrato de API y eventos | [Sección 3](#3-contrato-de-api-y-eventos) |
| Estrategia de extensibilidad | [Sección 4](#4-estrategia-de-extensibilidad): Telegram y un evento nuevo |
| Manejo de errores y resiliencia | [Sección 5](#5-manejo-de-errores-y-resiliencia): reintentos, límite de envío y DLQ |
| Endpoint único operativo | `entrypoints/api.py` |
| Ruteo por tipo de evento o canal | [Regla de ruteo](#regla-de-ruteo), en la sección 1, y `application/dispatcher.py` |
| Al menos un notificador real o simulado | `channels/`: Slack y Email reales, SMS simulado |
| Agregar `telegram` sin tocar el ruteo ni el controlador | `tests/extensibility/` lo agrega desde fuera |
| Pruebas del flujo principal y la extensibilidad | `tests/`: 134 pruebas y 100 % de cobertura, con ramas incluidas |
| README con Docker Compose | `README.md` y `compose.yaml` |

Las secciones de respaldo son:

- [6. El código y sus razones](#6-el-código-y-sus-razones)
- [7. Seguridad](#7-seguridad)
- [8. Rendimiento](#8-rendimiento)
- [9. Casos de borde y pruebas](#9-casos-de-borde-y-pruebas)
- [10. Plan de implementación](#10-plan-de-implementación)
- [11. Límites de la prueba de concepto](#11-límites-de-la-prueba-de-concepto)
- [12. Glosario](#12-glosario)

La estructura se completó con [arc42](https://arc42.org/overview/), una plantilla abierta para documentar arquitecturas. No es una norma formal y aquí se adaptó: se conservaron los nombres del reto y se tomaron de ella los temas que faltaban. La [sección 13](#13-correspondencia-con-arc42) muestra la correspondencia.

## 1. Overview y arquitectura

La API y el worker son dos procesos que solo se comunican por la base de datos. Se despliegan y escalan por separado, y una caída del proveedor nunca bloquea la recepción.

```mermaid
flowchart LR
    S["Servicios internos"] -->|HTTP| C
    subgraph API
        C["Controlador<br/>valida la forma y responde 202"] --> D["Despachador<br/>elige canales y crea las entregas"]
        D --> E["Eventos<br/>esquema, texto, canales, vigencia"]
    end
    D -->|una sola transacción| M[("MySQL<br/>notifications y deliveries")]
    M <-->|toma entregas y guarda su estado| P
    subgraph Worker
        P["Procesador<br/>limita, envía, reintenta o descarta"] --> A["Adaptadores<br/>Slack, Email, SMS"]
    end
    R["Registro de canales"] -.-> D
    R -.-> P
    A --> X["Proveedores externos"]
```

La API resuelve el destinatario y el texto antes de guardar. Así el worker recibe una entrega completa y no necesita conocer los eventos.

```mermaid
sequenceDiagram
    participant S as Servicio
    participant A as API
    participant M as MySQL
    participant W as Worker
    participant P as Proveedor
    S->>A: POST dispatch
    A->>A: valida evento y canales
    A->>M: petición + entregas
    A-->>S: 202 Accepted
    W->>M: toma una entrega
    W->>P: envía
    alt el proveedor acepta
        P-->>W: 2xx
        W->>M: delivered
    else el fallo es temporal
        P-->>W: 5xx, 429 o timeout
        W->>M: pending + espera
    end
```

La validación cubre todos los canales pedidos antes de guardar. Si uno no es válido, se rechaza la petición completa y no se envía nada.

### Regla de ruteo

El payload decide a dónde va cada notificación, en este orden:

1. Si trae `channels`, se usan exactamente esos canales.
2. Si no lo trae, se usan los canales por defecto de su `event_type`.
3. Cada canal elegido se busca por nombre en el registro. Si falta alguno, se rechaza la petición completa.

El despachador no contiene nombres de canales ni condiciones por evento, así que un canal o evento nuevo no lo modifica.

### Modelo de datos

```sql
CREATE TABLE notifications (
  id               CHAR(36) CHARACTER SET ascii PRIMARY KEY,
  client           VARCHAR(64)  NOT NULL,
  event_type       VARCHAR(64)  NOT NULL,
  idempotency_key  VARCHAR(255) CHARACTER SET ascii COLLATE ascii_bin NULL,
  request_hash     BINARY(32)   NOT NULL,
  created_at       DATETIME(3)  NOT NULL DEFAULT (UTC_TIMESTAMP(3)),
  UNIQUE KEY uq_idempotency (client, idempotency_key)
);

CREATE TABLE deliveries (
  id               CHAR(36) CHARACTER SET ascii PRIMARY KEY,
  notification_id  CHAR(36) CHARACTER SET ascii NOT NULL,
  channel          VARCHAR(32)  NOT NULL,
  status           ENUM('pending', 'processing', 'delivered', 'dead') NOT NULL DEFAULT 'pending',
  message          JSON         NOT NULL,
  attempts         INT UNSIGNED NOT NULL DEFAULT 0,
  available_at     DATETIME(3)  NULL DEFAULT (UTC_TIMESTAMP(3)),
  lease_id         CHAR(36) CHARACTER SET ascii NULL,
  expires_at       DATETIME(3)  NOT NULL,
  dead_reason      VARCHAR(32)  NULL,
  last_error       VARCHAR(500) NULL,
  provider_id      VARCHAR(255) NULL,
  updated_at       DATETIME(3)  NOT NULL DEFAULT (UTC_TIMESTAMP(3)),
  UNIQUE KEY uq_notification_channel (notification_id, channel),
  KEY ix_ready (channel, available_at),
  FOREIGN KEY (notification_id) REFERENCES notifications (id)
);
```

`available_at` indica cuándo se puede tomar una entrega: el próximo intento si está en `pending`, o el fin de la reserva si está en `processing`. Al terminar queda en `NULL`. Así, una sola consulta sobre `ix_ready` encuentra entregas nuevas, reintentos y reservas vencidas, sin recorrer el historial.

```sql
SELECT id, message, attempts, expires_at
FROM deliveries
WHERE channel = :channel AND available_at <= UTC_TIMESTAMP(3)
ORDER BY available_at
LIMIT :free_slots
FOR UPDATE SKIP LOCKED;
```

En la misma transacción, breve, se marcan como `processing`; el envío ocurre después, sin bloqueos abiertos. Se usa `READ COMMITTED` porque con `REPEATABLE READ` esta consulta también [bloquearía los huecos del índice](https://dev.mysql.com/doc/refman/8.4/en/innodb-transaction-isolation-levels.html) y frenaría la inserción de entregas nuevas.

La clave de idempotencia es única por cliente, así que un servicio no puede chocar con la de otro. Los identificadores son UUIDv7. Crecen con el tiempo, y eso evita insertar en puntos dispersos de la clave primaria.

### Despliegue

| Contenedor | Qué ejecuta | En producción |
| --- | --- | --- |
| `api` | Uvicorn con la API; es el único que recibe peticiones de otros servicios | Detrás de un gateway con HTTPS; se agregan réplicas según el tráfico |
| `worker` | Un proceso, con un grupo de hilos por canal | Uno por canal mientras el ritmo se controle en cada proceso |
| `mysql` | MySQL 8.4 con un volumen para los datos | Un servicio administrado, con respaldo |
| `slack-mock` y `mailpit` | Simuladores de Slack y de correo | No se despliegan |

La API y el worker comparten el mismo código y el mismo `Dockerfile`; solo cambia el comando de inicio. `compose.yaml` levanta los cinco contenedores en local.

## 2. Justificación de decisiones (trade-offs)

El diseño parte de prácticas publicadas y se queda con la solución más pequeña que las cumple. Las decisiones principales siguen la idea de los [ADR](https://adr.github.io), registros de decisiones de arquitectura: dan la razón, el costo y, cuando aplica, qué haría cambiarlas.

| Práctica | Cómo se aplica aquí |
| --- | --- |
| [Guardar el mensaje en la misma transacción que los datos](https://microservices.io/patterns/data/transactional-outbox) | La petición y sus entregas se guardan juntas; el worker las envía después |
| [Espera creciente con tope y variación al azar](https://builder.aws.com/content/3EumjoZascWd1oZiEgL8ORlv3qE/timeouts-retries-and-backoff-with-jitter) | 5 intentos, con ±20 % de variación |
| [Reintentar en un solo punto](https://builder.aws.com/content/3EumjoZascWd1oZiEgL8ORlv3qE/timeouts-retries-and-backoff-with-jitter) | Solo reintenta el procesador; el cliente HTTP y los adaptadores no |
| [Control de acceso y límites en cada endpoint](https://cheatsheetseries.owasp.org/cheatsheets/REST_Security_Cheat_Sheet.html) | Clave por servicio, 64 KB por petición y errores sin detalles internos |

### Qué es obligatorio y qué es elección

| Decisión | De dónde sale | Qué pasaría sin ella |
| --- | --- | --- |
| Endpoint único, ruteo por evento o canal, canales desacoplados | Lo pide el reto | No se cumple el reto |
| Guardar antes de responder `202` | Lo exige el diseño asíncrono | Un reinicio perdería notificaciones ya aceptadas |
| Una entrega por canal, reintentos y DLQ | Los exige el diseño; el reto pide proponer el manejo de fallos | Un fallo de Slack repetiría el email o perdería el mensaje |
| Idempotencia | La exige el diseño: quien llama reintentará tras un timeout | El usuario recibiría mensajes repetidos |
| Clave por servicio | La exige el riesgo: el Hub envía en nombre de la empresa | Cualquiera en la red podría enviar mensajes |
| Una base de datos transaccional | La exige guardar petición y entregas juntas | Habría eventos aceptados a medias |
| MySQL en concreto | Elección | PostgreSQL cumpliría igual |
| Python y FastAPI | Elección: el lenguaje es libre | PHP, Go o Java también servirían |
| Email y SMS además de Slack | Elección: el reto pide un canal | La extensibilidad se vería menos |

### Dos procesos y un núcleo independiente

El reto pide un sistema extensible, desacoplado y mantenible. De ahí salen las dos separaciones de esta arquitectura: quien recibe no es quien envía, y la lógica del Hub no conoce las herramientas que usa. Se compararon estas alternativas:

| Alternativa | Ventaja | Por qué no |
| --- | --- | --- |
| Una biblioteca compartida en cada servicio | No hay un servicio más que operar | Cada servicio seguiría manejando credenciales y fallos de los proveedores, lo que el reto quiere evitar |
| Un solo proceso que recibe y envía | Un despliegue en lugar de dos | Un pico de envíos competiría con la recepción, y no podrían escalar por separado |
| Un microservicio por canal | Aislamiento total entre canales | Un despliegue y un contrato más por canal, para adaptadores de menos de 100 líneas |
| Toda la lógica en el controlador, sin capas | Menos archivos al empezar | Cada canal nuevo tocaría el controlador, y probar el ruteo exigiría base de datos y red |

**Costo:** dos procesos que desplegar y algunas interfaces más que en un servicio simple. **Cuándo cambiar:** si un canal necesita escalar aparte, basta con iniciar un worker que solo tenga ese canal en `ENABLED_CHANNELS`; no hace falta otro servicio.

### Envío asíncrono, no dentro de la petición

Quien llama no debe esperar a Slack ni fallar porque Slack falla. **Costo:** el `202` no confirma la entrega, así que el resultado se consulta en los registros y no en la respuesta. Un envío síncrono sería más simple, pero sumaría la latencia de todos los proveedores y perdería mensajes si el proceso se cae.

### MySQL como cola, no un broker

El reto no pide MySQL. Lo que el diseño necesita es guardar de forma duradera, en una transacción, y que varios workers tomen trabajo sin repetirlo.

| Opción | ¿Cumple? | Costo o límite |
| --- | --- | --- |
| Memoria | No: un reinicio pierde lo aceptado | Ninguno; sirve solo para pruebas |
| SQLite | En parte: es duradero y transaccional | Un solo escritor a la vez, y API y worker tendrían que compartir disco |
| **MySQL 8.4 (elegida)** | Sí | Un servicio que operar; menor capacidad que un broker |
| PostgreSQL | Sí | El mismo. Añade índices parciales y avisos `LISTEN/NOTIFY` |
| Redis | En parte: es rápido y tiene colas | La durabilidad depende de cómo se configure, y la idempotencia y el historial quedan en memoria |
| RabbitMQ o SQS | Sí como cola, con DLQ incluida | Hace falta también una base para la idempotencia y un outbox para no perder eventos entre ambos |
| Kafka | Sí para volumen muy alto | Los reintentos con espera por mensaje hay que construirlos |

Entre MySQL y PostgreSQL no hay una ventaja técnica decisiva para este caso. Se elige MySQL porque forma parte del stack del equipo, y conviene operar lo que ya se conoce.

Varios workers toman filas distintas sin bloquearse gracias a `FOR UPDATE SKIP LOCKED`, que [el manual de MySQL](https://dev.mysql.com/doc/refman/8.4/en/innodb-locking-reads.html) contempla para tablas que funcionan como cola. El mismo manual advierte que no es seguro con replicación basada en sentencias, así que la réplica debe usar formato por filas.

El núcleo depende de una interfaz `DeliveryQueue`, así que pasar a un broker es escribir otro adaptador. **Cuándo cambiar:** si las entregas listas esperan más de lo aceptable aun después de agregar workers.

### Una entrega por canal, no una por petición

Cada canal tiene sus propios intentos, límites y estado. **Costo:** hay más filas y una petición puede terminar con resultados mixtos, por ejemplo email entregado y Slack en la DLQ. Con una sola tarea por petición, reintentar Slack repetiría el email.

### Al menos una vez, no exactamente una vez

Al recibir, la garantía es total mientras dura la clave: peticiones repetidas o simultáneas crean una sola notificación. Al enviar no puede serlo, porque MySQL y el proveedor no comparten una transacción. Preferimos un duplicado raro a un mensaje perdido.

| Momento | Qué se garantiza | Cómo |
| --- | --- | --- |
| La misma petición llega varias veces, incluso a la vez | Una sola notificación durante 24 horas | Clave única en MySQL por cliente y `Idempotency-Key`; un bloqueo mutuo se repite solo |
| MySQL guarda, pero la respuesta se pierde | Repetir con la misma clave devuelve lo ya guardado | La clave se guarda en la misma transacción que las entregas |
| Varios workers a la vez | Cada entrega la toma uno solo | `SKIP LOCKED` y una reserva con identificador |
| Falla un canal | Los demás no se repiten | Una entrega y un estado por canal |
| MySQL falla justo después de enviar | No se repite si vuelve en unos 30 segundos | El worker insiste en guardar el resultado mientras conserva la reserva |
| El worker cae después de enviar y antes de guardar | **Puede repetirse** esa entrega | La reserva vence y otro worker la envía |
| El proveedor recibe el mensaje, pero su respuesta se pierde | **Puede repetirse** esa entrega | Desde el Hub parece un fallo de red y se reintenta |

En los dos últimos casos el duplicado solo se evita con ayuda del proveedor. El webhook de Slack no ofrece una clave para reconocer repetidos. El email lleva un `Message-ID` fijo por entrega, que algunos buzones usan para descartarlos. Un canal cuyo proveedor acepte claves de idempotencia puede enviarle el `delivery_id`, que no cambia entre intentos.

### JSON simple, no JSON:API

[JSON:API](https://jsonapi.org/format/) modela recursos: exige `data` con un `type` y el tipo de contenido `application/vnd.api+json`. Aquí hay una sola operación, no hay recursos que consultar ni relacionar, y el ejemplo del reto usa JSON simple. Adoptarlo sumaría estructura sin usar sus ventajas: relaciones, paginación e inclusión de recursos. **Cuándo cambiar:** si el Hub llega a exponer consultas de notificaciones y entregas. En ese caso el despacho sería crear un recurso `notifications`.

### Python, no otro lenguaje

El lenguaje es libre. El Hub pasa casi todo el tiempo esperando a la red y a la base, así que la velocidad del lenguaje pesa poco. La seguridad depende más de validar, autenticar y cuidar secretos que del lenguaje.

| Opción | A favor | En contra |
| --- | --- | --- |
| **Python (elegido)** | Pydantic valida y documenta el contrato con el mismo código. Un canal nuevo ocupa pocas líneas. | Los tipos solo se revisan con mypy, no al ejecutar. Cada proceso aprovecha cerca de un núcleo. |
| PHP con Laravel | Colas, reintentos y trabajos fallidos ya incluidos; es parte del stack del equipo | El framework resolvería justo lo que el reto quiere ver diseñado |
| Go | Concurrencia barata y un solo binario | Más código para validar y dar formato a cada canal |
| Java con Spring | Tipado fuerte y ecosistema maduro | Más estructura y memoria para un servicio pequeño |

**Lo que se pierde con Python** es capacidad por proceso. En la prueba de carga, un proceso de API sostiene 100 peticiones por segundo pero se satura a 300; tres procesos sí las sostienen. **Cuándo cambiar:** si el costo de esos procesos llega a importar, Go sería la primera opción.

### FastAPI con código síncrono e hilos

FastAPI valida con Pydantic y publica el contrato OpenAPI a partir de los mismos modelos. El worker usa un grupo de hilos por canal, porque casi todo su tiempo es espera de red. **Costo:** cada envío simultáneo ocupa un hilo. `asyncio` admite más envíos por proceso, pero obliga a que todo adaptador sea asíncrono, y una sola llamada bloqueante detendría a todos los canales. Celery ya trae reintentos, pero necesita un broker aparte, y volvería la doble escritura entre base y cola.

### Patrones de diseño

| Patrón | Dónde | Qué aporta | Qué cuesta |
| --- | --- | --- | --- |
| Strategy | Clase base `Channel` | El procesador envía sin saber por qué canal | Una indirección más |
| Adapter | Cada canal | El formato del proveedor queda en un solo archivo | Un adaptador por proveedor |
| Registry | Canales y eventos | Sustituye los `if` y `switch` por canal | Un nombre equivocado se detecta al ejecutar, no al compilar |
| Puertos y adaptadores | Cola y almacenamiento | El núcleo se prueba sin base de datos | Más interfaces que en un CRUD simple |

El registro es una lista explícita. Python permite [descubrir módulos automáticamente](https://packaging.python.org/guides/creating-and-discovering-plugins/), y eso ahorraría la línea de registro. Se descarta porque cualquier archivo en la carpeta se ejecutaría al arrancar, y porque con la lista el verificador de tipos comprueba que cada uno sea un canal.

### Contenido común, no una plantilla por canal

Cada evento produce un título y un cuerpo, y cada canal les da formato. Con plantillas por combinación, 10 eventos y 4 canales serían 40 plantillas; así son 10 eventos y 4 formatos. **Costo:** los mensajes muy ricos, como botones de Slack, necesitarán una variante opcional por canal.

### Lo que se deja fuera a propósito

- **Broker y Celery:** MySQL ya cubre la cola con el volumen supuesto.
- **Herramienta de migraciones:** con un solo esquema inicial basta `schema.sql`. Se agrega con el primer cambio de tablas.
- **Contenedor de dependencias:** hay dos procesos y pocos objetos; se conectan a mano.
- **Cortacircuitos:** el máximo de intentos y el ritmo por canal ya acotan la carga. AWS advierte que [añade modos de funcionamiento difíciles de probar](https://builder.aws.com/content/3EumjoZascWd1oZiEgL8ORlv3qE/timeouts-retries-and-backoff-with-jitter).

## 3. Contrato de API y eventos

### Petición

```http
POST /v1/notifications/dispatch
Authorization: Bearer <clave del servicio>
Content-Type: application/json
Idempotency-Key: user-12345-welcome
```

```json
{
  "event_type": "USER_WELCOME",
  "channels": ["slack", "email"],
  "payload": {
    "user_id": "12345",
    "email": "dev@example.com",
    "message": "Bienvenido a la plataforma"
  }
}
```

| Campo | Tipo | Obligatorio | Regla |
| --- | --- | --- | --- |
| `event_type` | string | Sí | Mayúsculas, números y guion bajo, de 3 a 64 caracteres. Debe estar registrado. |
| `channels` | string\[\] | No | De 1 a 10 nombres. Los repetidos cuentan una vez. Si se omite, se usan los canales por defecto del evento. |
| `payload` | object | Sí | Lo validan el esquema del evento y el de cada canal elegido. |
| `Authorization` | cabecera | Sí | Clave propia de cada servicio interno. |
| `Idempotency-Key` | cabecera | No, recomendada | Hasta 255 caracteres ASCII. Se conserva 24 horas. |

El cuerpo completo admite hasta 64 KB. Los campos desconocidos dentro de `payload` se ignoran; en la raíz se rechazan, para detectar errores como `chanels`.

### Payload por evento y canal

`payload` reúne los datos del evento y los que exige cada canal elegido. Estos son los registrados hoy:

| Evento | Datos obligatorios | Canales por defecto | Vigencia |
| --- | --- | --- | --- |
| `USER_WELCOME` | `user_id` (string) y `message` (string, no vacío) | `email` | 24 horas |
| `PASSWORD_RESET` | `reset_url` (URL `http` o `https`) | `email` | 15 minutos |

| Canal | Datos que añade |
| --- | --- |
| `slack` | Ninguno: el destino lo define el webhook configurado |
| `email` | `email` (dirección válida) |
| `sms` | `phone` (formato internacional E.164, como `+525512345678`) |

Por ejemplo, `PASSWORD_RESET` por email y SMS lleva los datos del evento y los de ambos canales:

```json
{
  "event_type": "PASSWORD_RESET",
  "channels": ["email", "sms"],
  "payload": {
    "reset_url": "https://example.com/reset/abc123",
    "email": "dev@example.com",
    "phone": "+525512345678"
  }
}
```

### Respuesta aceptada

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

`202` significa que el evento quedó guardado, no que el mensaje llegó. Una petición repetida con la misma clave recibe la misma respuesta con la cabecera `Idempotency-Replayed: true`.

### Errores

Todos usan `application/problem+json`, el formato de [RFC 9457](https://datatracker.ietf.org/doc/html/rfc9457), con un `code` estable para programar contra él.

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

| HTTP | `code` | Cuándo | ¿Reintentar? |
| --- | --- | --- | --- |
| 400 | `INVALID_REQUEST` | JSON mal formado, falta un campo o `channels` está vacío | No |
| 401 | `UNAUTHORIZED` | Falta la clave del servicio o no es válida | No |
| 413 | `PAYLOAD_TOO_LARGE` | El cuerpo supera 64 KB | No |
| 415 | `UNSUPPORTED_MEDIA_TYPE` | El cuerpo no es JSON | No |
| 422 | `UNKNOWN_EVENT_TYPE` | El evento no está registrado | No |
| 422 | `CHANNEL_NOT_AVAILABLE` | El canal no existe o está deshabilitado | No |
| 422 | `INVALID_PAYLOAD` | Falta un dato del evento o del canal | No |
| 422 | `IDEMPOTENCY_KEY_REUSED` | La misma clave llegó con otro contenido | No |
| 500 | `INTERNAL_ERROR` | Fallo no previsto; no revela detalles internos | Sí, con la misma clave |
| 503 | `STORAGE_UNAVAILABLE` | MySQL no responde; incluye `Retry-After` | Sí, con la misma clave |

### Entrega interna

Es lo que la API guarda y el worker consume, una por canal. Lleva todo lo necesario para enviar, sin volver a leer la petición.

```json
{
  "delivery_id": "0197f3a2-6c1f-7b13-a0d4-6b7c8d9e0f12",
  "notification_id": "0197f3a2-6c1e-7d40-9b1a-3f5e2c7a8d11",
  "event_type": "USER_WELCOME",
  "channel": "email",
  "recipient": { "email": "dev@example.com" },
  "content": { "title": "Te damos la bienvenida", "body": "Bienvenido a la plataforma" },
  "expires_at": "2026-12-23T04:40:00Z"
}
```

## 4. Estrategia de extensibilidad

El núcleo solo conoce dos piezas. Un canal sabe **cómo** enviar; un evento sabe **qué** decir y por dónde va por defecto. Son estas:

```python
class Channel(ABC):
    name: ClassVar[str]
    recipient_schema: ClassVar[type[BaseModel]]  # datos que exige del payload
    policy: ClassVar[DeliveryPolicy] = DeliveryPolicy()  # intentos, ritmo, concurrencia

    @abstractmethod
    def send(self, delivery: Delivery) -> Receipt:
        """Lanza TransientError o PermanentError si falla."""


@dataclass(frozen=True)
class EventDefinition[P: BaseModel]:
    name: str
    payload_schema: type[P]
    default_channels: tuple[str, ...]
    ttl: timedelta
    render: Callable[[P], Content]
```

### Agregar Telegram

Hace falta un archivo nuevo, `channels/telegram.py`:

```python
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
        reply = post_json(self._url, {
            "chat_id": delivery.recipient["telegram_chat_id"],
            "text": f"{content.title}\n\n{content.body}",
        })
        return Receipt(provider_id=str(reply["result"]["message_id"]))
```

Y una línea en `channels/__init__.py`:

```python
CHANNELS: tuple[type[Channel], ...] = (SlackChannel, EmailChannel, SmsChannel, TelegramChannel)
```

`post_json` es la función que comparten los canales HTTP. Aplica el timeout, reutiliza conexiones y convierte cada respuesta fallida en `TransientError` o `PermanentError`. Un canal nuevo no repite esa lógica.

Por último se activa en la configuración, con `TELEGRAM_BOT_TOKEN` y `"telegram"` en `ENABLED_CHANNELS`. WhatsApp o Push seguirían los mismos tres pasos.

Desde ese momento `"channels": ["telegram"]` funciona, con validación, reintentos, límites y DLQ incluidos. No cambian el controlador, el despachador, el procesador ni la base de datos.

### Agregar un evento

También es un archivo, `events/payment_failed.py`, y una línea en la lista `EVENTS`:

```python
class PaymentFailedPayload(BaseModel):
    order_id: str
    amount: Decimal


PAYMENT_FAILED = EventDefinition(
    name="PAYMENT_FAILED",
    payload_schema=PaymentFailedPayload,
    default_channels=("email", "slack"),
    ttl=timedelta(hours=24),
    render=lambda payload: Content(
        title="No pudimos procesar tu pago",
        body=f"El pago de {payload.amount} del pedido {payload.order_id} fue rechazado.",
    ),
)
```

El evento funciona con todos los canales existentes, sin tocar ninguno.

### Cómo se comprueba

Una prueba registra un canal ficticio `telegram` desde el propio test, le envía un evento por el endpoint y verifica la entrega. Si algún día agregar un canal exige tocar el núcleo, esa prueba falla.

## 5. Manejo de errores y resiliencia

Cada adaptador clasifica el fallo como temporal o permanente, y el procesador decide qué hacer. Solo se reintenta lo que puede mejorar con el tiempo.

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> processing: un worker la toma
    processing --> pending: fallo temporal
    processing --> delivered: éxito
    processing --> dead: error permanente, intentos agotados o vencida
    dead --> pending: reproceso manual
    delivered --> [*]
```

### Reintentos

| Fallo | Ejemplos | Acción |
| --- | --- | --- |
| Temporal | Error de red, timeout de 10 s, HTTP 408 y 5xx, SMTP 4xx | Reintentar con espera creciente |
| Límite del proveedor | HTTP 429 | Esperar lo que indique `Retry-After` o la espera calculada, la mayor de las dos, con un tope de una hora |
| Permanente | Otros HTTP 4xx, SMTP 5xx | A la DLQ sin reintentar |
| Desconocido | Excepción no clasificada | Tratar como temporal; el máximo de intentos lo acota |

Por defecto hay 5 intentos, con esperas de 10 s, 40 s, 2 min 40 s y 10 min 40 s: unos 14 minutos en total. Cada espera varía ±20 % al azar para que las entregas fallidas no vuelvan todas a la vez.

### Límite de envío

Cada canal declara su ritmo máximo. Slack, por ejemplo, admite [un mensaje por segundo por webhook](https://docs.slack.dev/apis/web-api/rate-limits), con ráfagas cortas. El procesador no toma más entregas de las que puede enviar, así que el exceso espera en la cola sin gastar intentos. Cada canal tiene además su propia concurrencia, para que uno lento no frene a los demás.

### Caída de un worker

Al tomar una entrega, el worker la reserva 3 minutos y suma un intento. Si se cae, la reserva vence y otro la retoma. Como el intento ya contó, un mensaje que siempre tumba al worker acaba en la DLQ. Cada reserva lleva un identificador, y un worker que la perdió ya no puede sobrescribir el resultado.

### DLQ

La DLQ son las entregas en estado `dead`. No hay una segunda cola, así que mover una entrega es un solo cambio de estado que no puede quedar a medias. Se guardan el motivo, el último error y el número de intentos. Tras corregir la causa, un comando devuelve las que siguen vigentes a `pending` con los intentos en cero.

### Vigencia

Cada evento define cuánto tiempo tiene sentido enviarlo. Un código de acceso que llega una hora tarde confunde más de lo que ayuda. Las entregas vencidas pasan a la DLQ con el motivo `EXPIRED`.

### Observabilidad

Los registros son JSON e incluyen `notification_id`, `delivery_id`, canal, intento y duración. No incluyen destinatarios ni contenido, porque son datos personales. Conviene alertar por la antigüedad de la entrega pendiente más vieja y por el crecimiento de la DLQ en cada canal.

## 6. El código y sus razones

### Estructura del código

Las dependencias apuntan hacia adentro: `domain` no importa nada del proyecto, y ni `domain` ni `application` conocen FastAPI, MySQL o Slack. Una prueba automática revisa esos imports.

```text
notification_hub/
  domain/          modelos, errores, interfaces y cálculo de esperas
  application/     despachador, worker y procesador
  channels/        un archivo por canal: slack, email, sms
  events/          un archivo por evento: user_welcome, password_reset
  infrastructure/  cola en MySQL, envío HTTP, configuración y registros
  entrypoints/     API, worker y comando de la DLQ
schema.sql
tests/
  unit/  integration/  extensibility/
dev/               simulador de Slack, prueba de carga y creación de claves
```

Los objetos se conectan en un solo lugar, al arrancar cada proceso, sin contenedor de dependencias.

### Recorrido de una petición

Cada archivo tiene un solo motivo para cambiar. Esta es la ruta de una petición, en orden:

| Archivo | Qué hace | Por qué está separado |
| --- | --- | --- |
| `entrypoints/api.py` | Autentica, valida la forma y traduce los errores a HTTP | El núcleo no conoce la API: lanza errores propios y una tabla les asigna su código HTTP |
| `application/dispatcher.py` | Elige canales, valida los datos y crea las entregas | Recibe los registros al construirse. Por eso una prueba agrega Telegram sin modificarlo |
| `infrastructure/mysql_queue.py` | Guarda, reserva y actualiza entregas | Todo el SQL queda en un archivo; cambiar de cola es reemplazarlo |
| `application/worker.py` | Decide cuántas entregas tomar y las reparte en hilos | El ritmo y la concurrencia no se mezclan con el resultado de cada envío |
| `application/processor.py` | Envía una entrega y decide si termina, se reintenta o va a la DLQ | Es el único lugar que reintenta, y se prueba sin base de datos, hilos ni red |
| `channels/` | Da formato, envía y clasifica el fallo | Todo lo de un proveedor vive en un archivo, incluida su configuración |
| `events/` | Declara datos, texto, canales y vigencia | Un evento nuevo no toca ningún canal |

### Decisiones de implementación

| Decisión | Por qué | Qué cuesta |
| --- | --- | --- |
| SQL explícito, no un ORM | La cola depende de la sentencia exacta: `SKIP LOCKED` y actualizar solo si la reserva sigue siendo propia | Las filas se convierten a mano |
| Canales como clases y eventos como datos | Un canal tiene configuración y comportamiento; un evento solo declara | Son dos formas distintas de extender |
| Los datos que exige un canal se declaran en la clase | La API los valida sin crear el canal, así que no lee sus credenciales | Las clases deben respetar esa convención; mypy y la prueba de extensibilidad la cubren |
| El texto se genera al recibir, no al enviar | Un dato inválido se informa en la respuesta, y el worker no conoce los eventos | Corregir un texto no cambia lo que ya está en la cola |
| Pydantic en los bordes, `dataclass` inmutables dentro | Los datos externos se validan una vez, al entrar | Hay dos tipos de modelo |
| Dos excepciones, `TransientError` y `PermanentError` | El canal sabe qué significa cada fallo; el procesador sabe qué hacer con él | Cada adaptador debe clasificar los suyos |
| El identificador de reserva va en cada actualización | Un worker que se retrasó no pisa el resultado de otro | Una columna más |
| Insistir en guardar después de enviar | Una caída breve de MySQL no provoca un envío repetido | Ocupa un hilo unos 30 segundos si MySQL no vuelve |

## 7. Seguridad

El Hub puede enviar mensajes en nombre de la empresa y cada SMS cuesta dinero, así que toda petición se autentica. Los riesgos siguen la lista [OWASP API Security Top 10 de 2023](https://owasp.org/www-project-api-security/).

| Riesgo | Control |
| --- | --- |
| Autenticación débil (API2) | Una clave aleatoria de 256 bits por servicio. Solo se guarda su hash SHA-256 y se compara en tiempo constante. Cada clave se revoca por separado. |
| Consumo sin límites (API4) | 64 KB por petición, 10 canales como máximo, ritmo por canal y timeout de 10 s en cada operación de red |
| Peticiones a destinos ajenos (API7) | Las URL de los proveedores salen solo de la configuración, nunca del payload, y no se siguen redirecciones |
| Mala configuración (API8) | El proceso no arranca si falta una variable. La API no lee las credenciales de los proveedores, así que en producción basta con dárselas al worker. La API y el worker corren sin usuario root. |
| Confianza excesiva en terceros (API10) | El resultado se decide por el código de respuesta, no por su contenido, y el texto de error se recorta antes de guardarlo |
| Inyección de contenido | Slack recibe el texto escapado y el email sale como texto plano. Todo el SQL usa parámetros. |
| Fuga de secretos y datos personales | Secretos en variables de entorno, tipo `SecretStr`. Los registros no llevan claves, destinatarios ni contenido. |

HTTPS termina en el proxy o gateway que está delante del servicio.

## 8. Rendimiento

La meta es responder el `202` con un p95 menor a 50 ms a 100 peticiones por segundo. En la prueba de carga el p95 fue de 10.5 ms, con un solo proceso de API y sin errores en 3,000 peticiones.

| Ritmo | Procesos de API | p50 | p95 | p99 |
| --- | --- | --- | --- | --- |
| 100 por segundo | 1 | 7.7 ms | 10.5 ms | 16.8 ms |
| 300 por segundo | 3 | 12.8 ms | 25.2 ms | 145.3 ms |

Se midió sin contenedores, en una máquina de 4 CPU que también corría MySQL, el worker y el generador de carga.

Estas cifras son de recepción. El envío va al ritmo que permite cada proveedor: por defecto hasta 10 mensajes por segundo por canal, y uno en Slack. Un pico se absorbe en la cola; un volumen sostenido mayor exige subir `max_per_second` según el contrato con el proveedor.

- **Recepción:** no hay llamadas externas. Son dos inserciones en una transacción, con todas las entregas en una sola sentencia.
- **Consulta de la cola:** `ix_ready` solo recorre entregas vivas, aunque el historial tenga millones de filas.
- **Worker:** si encuentra trabajo, vuelve a consultar de inmediato. Solo espera 500 ms cuando la cola está vacía.
- **Conexiones:** las de MySQL y las HTTP hacia proveedores se reutilizan.
- **Escala:** se agregan procesos de API o de worker sin coordinación entre ellos, salvo el ritmo por canal descrito en los límites.

## 9. Casos de borde y pruebas

| Caso | Comportamiento esperado |
| --- | --- |
| `channels` con repetidos | Una sola entrega por canal |
| `channels` vacío | `400`; para usar los canales por defecto hay que omitir el campo |
| Un canal válido y otro desconocido | `422` y no se envía nada |
| Se pide email sin `payload.email` | `422` con la ruta del campo que falta |
| Dos peticiones simultáneas con la misma clave | Una crea las entregas; la otra espera y recibe la misma respuesta |
| La misma clave con otro contenido | `422 IDEMPOTENCY_KEY_REUSED`, como propone el [borrador del IETF](https://www.ietf.org/archive/id/draft-ietf-httpapi-idempotency-key-header-08.html) |
| MySQL caído al recibir | `503`; se guarda todo o nada, y repetir con la misma clave es seguro |
| Canal deshabilitado con entregas pendientes | Siguen guardadas. Al habilitarlo se envían, salvo las vencidas, que pasan a la DLQ |
| Canal habilitado sin su configuración | El worker no arranca e indica la variable que falta |
| Texto con HTML o `<!channel>` de Slack | Slack lo recibe escapado y el email va como texto plano; el payload no puede inyectar formato ni menciones masivas |
| URL de webhook enviada en el payload | Se ignora; los destinos salen solo de la configuración |

### Estrategia de pruebas

- **Unitarias:** ruteo, cálculo de esperas, formato de cada canal y clasificación de errores, con un proveedor simulado que responde 200, 404, 429 o 500, entre otros, o no está disponible.
- **De integración:** del endpoint a la entrega, con MySQL real y la API y el worker como procesos reales, un webhook que responde 200, 404 o 503 y un servidor de correo local.
- **De concurrencia:** dos workers sobre la misma cola nunca toman la misma entrega, una reserva vencida se recupera y 40 peticiones simultáneas con la misma clave crean una sola notificación.
- **De extensibilidad:** el canal ficticio `telegram`, registrado solo desde la prueba.

La cobertura exigida es 100 %, con ramas incluidas y sin líneas excluidas. La ejecución de pruebas falla si baja de ahí.

## 10. Plan de implementación

Cada etapa termina con sus pruebas en verde antes de empezar la siguiente.

| Etapa | Qué se construye | Está lista cuando |
| --- | --- | --- |
| 1. Núcleo | Modelos, interfaces, registros, despachador y cálculo de esperas | Las pruebas unitarias pasan sin base de datos ni red |
| 2. Persistencia | Tablas, cola en MySQL e idempotencia | Dos workers no toman la misma entrega y una reserva vencida se recupera |
| 3. API | Endpoint, autenticación, validación y errores | Cada código de error del contrato tiene su prueba |
| 4. Canales y worker | Slack, Email por SMTP, SMS simulado, reintentos y DLQ | Un evento llega a los tres canales, y un fallo de Slack no afecta al email |
| 5. Extensibilidad y entrega | Prueba del canal `telegram`, Docker Compose, prueba de carga y README | `docker compose up` levanta todo y el ejemplo del reto funciona |

Docker Compose incluye MySQL, un receptor que imita el webhook de Slack y un buzón SMTP local. Se puede probar sin cuentas externas.

## 11. Límites de la prueba de concepto

| Límite | Qué haría falta en producción |
| --- | --- |
| Todo servicio autenticado puede usar cualquier evento y canal | Permisos por servicio |
| Sin límite de peticiones por servicio | Cuota en el gateway |
| El ritmo de envío se controla en cada worker | Un contador compartido antes de usar más de un worker por canal |
| SMS simulado | Un adaptador con el proveedor elegido |
| Las tablas crecen sin límite | Borrado periódico de entregas antiguas, que además contienen datos personales |

## 12. Glosario

| Término | Significado |
| --- | --- |
| Evento | Lo que ocurrió y se quiere avisar, por ejemplo `USER_WELCOME` |
| Canal | Medio de envío: Slack, email o SMS |
| Notificación | Una petición aceptada, con una entrega por canal |
| Entrega | Un mensaje para un canal, con sus propios intentos y estado |
| Reserva | Tiempo durante el que un worker tiene una entrega solo para él |
| Vigencia | Plazo en el que todavía tiene sentido enviar un evento |
| DLQ | Entregas que ya no se intentan y esperan revisión (*dead letter queue*) |
| Idempotencia | Repetir la misma petición produce el mismo resultado, sin duplicados |

## 13. Correspondencia con arc42

| Sección de arc42 | Dónde está aquí |
| --- | --- |
| 1. Introducción y objetivos | Resumen |
| 2. Restricciones | Supuestos, en el Resumen |
| 3. Contexto y alcance | Alcance, en el Resumen; servicios y proveedores, en el primer diagrama de la sección 1 |
| 4. Estrategia de solución | Las tres decisiones del Resumen |
| 5. Vista de bloques | Secciones 1 y 6 |
| 6. Vista de ejecución | Diagrama de secuencia de la sección 1 y diagrama de estados de la sección 5 |
| 7. Vista de despliegue | Despliegue, en la sección 1 |
| 8. Conceptos transversales | Secciones 5 y 7, y patrones de diseño en la sección 2 |
| 9. Decisiones de arquitectura | Sección 2 |
| 10. Requisitos de calidad | Objetivos de calidad, en el Resumen, y secciones 8 y 9 |
| 11. Riesgos y deuda técnica | Sección 11 |
| 12. Glosario | Sección 12 |

El contrato de la API, la guía de extensibilidad y el plan de implementación no tienen una sección propia en arc42. Están aparte porque los pide el reto o porque ayudan a evaluarlo.

## 14. Fuentes

- [Límites de la API de Slack](https://docs.slack.dev/apis/web-api/rate-limits)
- [MySQL 8.4: lecturas con bloqueo y SKIP LOCKED](https://dev.mysql.com/doc/refman/8.4/en/innodb-locking-reads.html)
- [MySQL 8.4: niveles de aislamiento](https://dev.mysql.com/doc/refman/8.4/en/innodb-transaction-isolation-levels.html)
- [Patrón transactional outbox](https://microservices.io/patterns/data/transactional-outbox)
- [AWS: timeouts, reintentos y espera con variación](https://builder.aws.com/content/3EumjoZascWd1oZiEgL8ORlv3qE/timeouts-retries-and-backoff-with-jitter)
- [OWASP API Security Top 10](https://owasp.org/www-project-api-security/)
- [OWASP: guía de seguridad REST](https://cheatsheetseries.owasp.org/cheatsheets/REST_Security_Cheat_Sheet.html)
- [Python: descubrimiento de plugins](https://packaging.python.org/guides/creating-and-discovering-plugins/)
- [RFC 9457: Problem Details for HTTP APIs](https://datatracker.ietf.org/doc/html/rfc9457)
- [Especificación JSON:API 1.1](https://jsonapi.org/format/)
- [Borrador 08 del IETF: cabecera Idempotency-Key](https://www.ietf.org/archive/id/draft-ietf-httpapi-idempotency-key-header-08.html)
- [arc42: plantilla para documentar arquitecturas](https://arc42.org/overview/)
- [ADR: registros de decisiones de arquitectura](https://adr.github.io)
