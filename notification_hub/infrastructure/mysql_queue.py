import json
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC
from typing import Any
from uuid import uuid7

from sqlalchemy import Connection, Engine, Row, bindparam, create_engine, text
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from ..domain.errors import IdempotencyKeyReused, StorageUnavailable
from ..domain.models import (
    Accepted,
    AcceptedDelivery,
    Claim,
    Content,
    DeadReason,
    Delivery,
    Notification,
    Receipt,
)

LEASE_SECONDS = 180  # cubre un envío lento más los reintentos al guardar el resultado
IDEMPOTENCY_HOURS = 24
MAX_ERROR_LENGTH = 500
ENQUEUE_ATTEMPTS = 5
DEADLOCK = 1213  # código de error de MySQL

_INSERT_NOTIFICATION = text("""
    INSERT INTO notifications (id, client, event_type, idempotency_key, request_hash)
    VALUES (:id, :client, :event_type, :idempotency_key, :request_hash)
""")
# Solo parámetros en VALUES: así PyMySQL agrupa todas las filas en una sentencia.
_INSERT_DELIVERY = text("""
    INSERT INTO deliveries (id, notification_id, channel, message, expires_at)
    VALUES (:id, :notification_id, :channel, :message, :expires_at)
""")
_FIND_BY_KEY = text(f"""
    SELECT id, request_hash,
           created_at < UTC_TIMESTAMP(3) - INTERVAL {IDEMPOTENCY_HOURS} HOUR AS is_old
    FROM notifications WHERE client = :client AND idempotency_key = :key
""")  # noqa: S608  constante propia
_FORGET_KEY = text("UPDATE notifications SET idempotency_key = NULL WHERE id = :id")
_FIND_DELIVERIES = text(
    "SELECT id, channel FROM deliveries WHERE notification_id = :id ORDER BY id"
)
_FIND_READY = text("""
    SELECT id, notification_id, channel, message, attempts, expires_at
    FROM deliveries
    WHERE channel = :channel AND available_at <= UTC_TIMESTAMP(3)
    ORDER BY available_at
    LIMIT :limit
    FOR UPDATE SKIP LOCKED
""")
_LEASE = text(f"""
    UPDATE deliveries
    SET status = 'processing', attempts = attempts + 1, lease_id = :lease_id,
        available_at = UTC_TIMESTAMP(3) + INTERVAL {LEASE_SECONDS} SECOND,
        updated_at = UTC_TIMESTAMP(3)
    WHERE id IN :ids
""").bindparams(bindparam("ids", expanding=True))  # noqa: S608  constante propia

# lease_id evita que un worker que perdió su reserva pise el resultado de otro.
_DELIVERED = text("""
    UPDATE deliveries
    SET status = 'delivered', provider_id = :provider_id, last_error = NULL,
        lease_id = NULL, available_at = NULL, updated_at = UTC_TIMESTAMP(3)
    WHERE id = :id AND lease_id = :lease_id
""")
_RETRY = text("""
    UPDATE deliveries
    SET status = 'pending', last_error = :error, lease_id = NULL,
        available_at = UTC_TIMESTAMP(3) + INTERVAL :delay_us MICROSECOND,
        updated_at = UTC_TIMESTAMP(3)
    WHERE id = :id AND lease_id = :lease_id
""")
_BURY = text("""
    UPDATE deliveries
    SET status = 'dead', dead_reason = :reason, last_error = :error,
        lease_id = NULL, available_at = NULL, updated_at = UTC_TIMESTAMP(3)
    WHERE id = :id AND lease_id = :lease_id
""")
_LIST_DEAD = text("""
    SELECT id, channel, dead_reason, attempts, last_error, updated_at
    FROM deliveries WHERE status = 'dead' AND (:channel IS NULL OR channel = :channel)
    ORDER BY updated_at DESC LIMIT :limit
""")
_REPLAY = text("""
    UPDATE deliveries
    SET status = 'pending', attempts = 0, dead_reason = NULL,
        available_at = UTC_TIMESTAMP(3), updated_at = UTC_TIMESTAMP(3)
    WHERE status = 'dead' AND expires_at > UTC_TIMESTAMP(3)
      AND (:channel IS NULL OR channel = :channel) AND (:id IS NULL OR id = :id)
""")


class _Deadlock(StorageUnavailable):
    """MySQL deshizo la transacción entera, así que repetirla es seguro."""


def connect(database_url: str) -> Engine:
    # READ COMMITTED: con REPEATABLE READ, reservar entregas bloquearía huecos del índice
    # y frenaría la inserción de otras nuevas.
    return create_engine(
        database_url,
        isolation_level="READ COMMITTED",
        pool_pre_ping=True,
        pool_size=20,
        max_overflow=20,
        pool_timeout=3,
        connect_args={"connect_timeout": 3, "read_timeout": 10, "write_timeout": 10},
    )


class MySQLQueue:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def enqueue(self, notification: Notification) -> Accepted:
        for _ in range(ENQUEUE_ATTEMPTS):
            with suppress(_Deadlock):
                try:
                    return self._insert(notification)
                except IntegrityError:
                    if notification.idempotency_key is None:
                        raise
                if replay := self._find_replay(notification):
                    return replay
        raise StorageUnavailable("Hay demasiadas peticiones simultáneas; intenta de nuevo.")

    def _insert(self, notification: Notification) -> Accepted:
        with self._transaction() as db:
            db.execute(
                _INSERT_NOTIFICATION,
                {
                    "id": notification.id,
                    "client": notification.client,
                    "event_type": notification.event_type,
                    "idempotency_key": notification.idempotency_key,
                    "request_hash": notification.request_hash,
                },
            )
            db.execute(_INSERT_DELIVERY, [_to_row(item) for item in notification.deliveries])
        return Accepted(
            notification.id,
            tuple(AcceptedDelivery(item.id, item.channel) for item in notification.deliveries),
        )

    def _find_replay(self, notification: Notification) -> Accepted | None:
        """Lo guardado con la misma clave, o None si la clave ya venció y quedó libre."""
        with self._transaction() as db:
            found = db.execute(
                _FIND_BY_KEY, {"client": notification.client, "key": notification.idempotency_key}
            ).one_or_none()
            if found is None:
                return None  # otra petición acaba de liberar la clave
            if found.is_old:
                db.execute(_FORGET_KEY, {"id": found.id})
                return None
            if found.request_hash != notification.request_hash:
                raise IdempotencyKeyReused("La Idempotency-Key ya se usó con otro contenido.")
            rows = db.execute(_FIND_DELIVERIES, {"id": found.id}).all()
        return Accepted(
            found.id, tuple(AcceptedDelivery(row.id, row.channel) for row in rows), replayed=True
        )

    def claim(self, channel: str, limit: int) -> list[Claim]:
        lease_id = str(uuid7())
        with self._transaction() as db:
            rows = db.execute(_FIND_READY, {"channel": channel, "limit": limit}).all()
            if rows:
                db.execute(_LEASE, {"lease_id": lease_id, "ids": [row.id for row in rows]})
        return [Claim(_to_delivery(row), row.attempts + 1, lease_id) for row in rows]

    def mark_delivered(self, claim: Claim, receipt: Receipt) -> None:
        self._finish(_DELIVERED, claim, provider_id=(receipt.provider_id or "")[:255] or None)

    def retry_later(self, claim: Claim, delay: float, error: str) -> None:
        self._finish(
            _RETRY, claim, delay_us=round(delay * 1_000_000), error=error[:MAX_ERROR_LENGTH]
        )

    def bury(self, claim: Claim, reason: DeadReason, error: str) -> None:
        self._finish(_BURY, claim, reason=reason.value, error=error[:MAX_ERROR_LENGTH])

    def list_dead(self, channel: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._transaction() as db:
            rows = db.execute(_LIST_DEAD, {"channel": channel, "limit": limit}).mappings()
            return [dict(row) for row in rows]

    def replay_dead(self, channel: str | None = None, delivery_id: str | None = None) -> int:
        """Devuelve a la cola las entregas muertas que siguen vigentes."""
        with self._transaction() as db:
            return db.execute(_REPLAY, {"channel": channel, "id": delivery_id}).rowcount

    def _finish(self, statement: Any, claim: Claim, **values: Any) -> None:
        with self._transaction() as db:
            db.execute(statement, {"id": claim.delivery.id, "lease_id": claim.lease_id, **values})

    @contextmanager
    def _transaction(self) -> Iterator[Connection]:
        try:
            with self._engine.begin() as connection:
                yield connection
        except PoolTimeout as error:
            raise StorageUnavailable("No hay conexiones libres.") from error
        except (OperationalError, InterfaceError) as error:
            is_deadlock = error.orig is not None and error.orig.args[:1] == (DEADLOCK,)
            kind = _Deadlock if is_deadlock else StorageUnavailable
            raise kind("El almacenamiento no está disponible.") from error


def _to_row(delivery: Delivery) -> dict[str, Any]:
    return {
        "id": delivery.id,
        "notification_id": delivery.notification_id,
        "channel": delivery.channel,
        "expires_at": delivery.expires_at.astimezone(UTC).replace(tzinfo=None),
        "message": json.dumps(
            {
                "event_type": delivery.event_type,
                "recipient": delivery.recipient,
                "content": {"title": delivery.content.title, "body": delivery.content.body},
            }
        ),
    }


def _to_delivery(row: Row[Any]) -> Delivery:
    message = json.loads(row.message)
    return Delivery(
        id=row.id,
        notification_id=row.notification_id,
        event_type=message["event_type"],
        channel=row.channel,
        recipient=message["recipient"],
        content=Content(**message["content"]),
        expires_at=row.expires_at.replace(tzinfo=UTC),
    )
