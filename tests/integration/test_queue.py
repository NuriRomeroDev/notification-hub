from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError

from notification_hub.domain.errors import IdempotencyKeyReused, StorageUnavailable
from notification_hub.domain.models import DeadReason, Notification, Receipt
from notification_hub.infrastructure.mysql_queue import MySQLQueue, connect
from tests.fakes import make_delivery


def make_notification(number=1, channels=("slack",), key=None, client="billing", **delivery):
    return Notification(
        id=f"notification-{number}",
        client=client,
        event_type="USER_WELCOME",
        idempotency_key=key,
        request_hash=b"h" * 32,
        deliveries=tuple(
            make_delivery(
                id=f"{number}-{channel}",
                notification_id=f"notification-{number}",
                channel=channel,
                **delivery,
            )
            for channel in channels
        ),
    )


def expire_lease(engine):
    with engine.begin() as db:
        db.execute(
            text("UPDATE deliveries SET available_at = UTC_TIMESTAMP(3) - INTERVAL 1 SECOND")
        )


def test_claim_returns_what_was_saved(queue):
    notification = make_notification(channels=("slack", "email"))
    queue.enqueue(notification)
    [claim] = queue.claim("email", 10)
    expected = notification.deliveries[1]
    difference = abs(claim.delivery.expires_at - expected.expires_at)
    assert difference < timedelta(milliseconds=1)
    assert replace(claim.delivery, expires_at=expected.expires_at) == expected
    assert claim.attempt == 1
    assert queue.claim("email", 10) == []


def test_saves_all_or_nothing(queue, rows):
    broken = make_notification(channels=("slack", "x" * 33))
    with pytest.raises(Exception, match="Data too long"):
        queue.enqueue(broken)
    assert rows() == []
    queue.enqueue(make_notification())  # el id quedó libre


def test_delivered_leaves_the_queue(queue, engine, rows):
    queue.enqueue(make_notification())
    [claim] = queue.claim("slack", 1)
    queue.mark_delivered(claim, Receipt("p" * 300))
    [row] = rows()
    assert (row.status, row.available_at, len(row.provider_id)) == ("delivered", None, 255)


def test_retry_waits_and_counts_the_attempt(queue, engine):
    queue.enqueue(make_notification())
    [claim] = queue.claim("slack", 1)
    queue.retry_later(claim, 0.3, "HTTP 503")
    assert queue.claim("slack", 1) == []
    with engine.begin() as db:
        db.execute(text("DO SLEEP(0.35)"))
    [again] = queue.claim("slack", 1)
    assert again.attempt == 2


def test_expired_lease_is_recovered_and_the_old_worker_cannot_write(queue, engine, rows):
    queue.enqueue(make_notification())
    [lost] = queue.claim("slack", 1)
    expire_lease(engine)
    [recovered] = queue.claim("slack", 1)
    assert recovered.attempt == 2

    queue.bury(lost, DeadReason.REJECTED, "tarde")
    assert rows()[0].status == "processing"
    queue.mark_delivered(recovered, Receipt())
    assert rows()[0].status == "delivered"


def test_concurrent_workers_never_share_a_delivery(queue):
    for number in range(60):
        queue.enqueue(make_notification(number))

    def drain(_):
        taken = []
        while claims := queue.claim("slack", 4):
            taken += [claim.delivery.id for claim in claims]
        return taken

    with ThreadPoolExecutor(6) as pool:
        taken = [item for part in pool.map(drain, range(6)) for item in part]
    # Un worker puede ver la cola vacía mientras otro tiene filas bloqueadas; ninguna se repite.
    taken += drain(None)
    assert sorted(taken) == sorted(f"{number}-slack" for number in range(60))


def test_same_key_returns_the_first_answer(queue, rows):
    first = queue.enqueue(make_notification(1, key="k", channels=("slack", "email")))
    second = queue.enqueue(make_notification(2, key="k", channels=("slack", "email")))
    assert not first.replayed
    assert second.replayed
    assert second.notification_id == first.notification_id
    assert set(second.deliveries) == set(first.deliveries)
    assert len(rows()) == 2


def test_simultaneous_requests_with_the_same_key_create_one(queue, rows):
    with ThreadPoolExecutor(8) as pool:
        accepted = list(pool.map(lambda n: queue.enqueue(make_notification(n, key="k")), range(8)))
    assert len({item.notification_id for item in accepted}) == 1
    assert sum(not item.replayed for item in accepted) == 1
    assert len(rows()) == 1


def test_key_with_other_content_is_rejected(queue):
    queue.enqueue(make_notification(1, key="k"))
    with pytest.raises(IdempotencyKeyReused):
        queue.enqueue(replace(make_notification(2, key="k"), request_hash=b"x" * 32))


def test_keys_belong_to_each_client(queue, rows):
    queue.enqueue(make_notification(1, key="k", client="billing"))
    assert not queue.enqueue(make_notification(2, key="k", client="users")).replayed


def test_key_is_free_after_a_day(queue, engine):
    queue.enqueue(make_notification(1, key="k"))
    with engine.begin() as db:
        db.execute(text("UPDATE notifications SET created_at = created_at - INTERVAL 25 HOUR"))
    assert queue.enqueue(make_notification(2, key="k")).notification_id == "notification-2"
    assert queue.enqueue(make_notification(3, key="k")).notification_id == "notification-2"


def test_dead_letters_can_be_listed_and_replayed(queue, rows):
    queue.enqueue(make_notification(1))
    queue.enqueue(make_notification(2, expires_at=datetime.now(UTC) - timedelta(hours=1)))
    for claim in queue.claim("slack", 10):
        queue.bury(claim, DeadReason.REJECTED, "e" * 900)

    dead = queue.list_dead("slack")
    assert {row["dead_reason"] for row in dead} == {"REJECTED"}
    assert {len(row["last_error"]) for row in dead} == {500}
    assert queue.list_dead("email") == []

    assert queue.replay_dead(channel="email") == 0
    assert queue.replay_dead() == 1  # la vencida no vuelve
    [claim] = queue.claim("slack", 10)
    assert (claim.delivery.id, claim.attempt) == ("1-slack", 1)


def test_unreachable_database_is_reported_as_unavailable():
    queue = MySQLQueue(connect("mysql+pymysql://hub:hub@127.0.0.1:1/hub"))
    with pytest.raises(StorageUnavailable):
        queue.enqueue(make_notification())


def test_ready_query_uses_its_index(queue, engine):
    with engine.begin() as db:
        plan = db.execute(
            text(
                "EXPLAIN FORMAT=TREE SELECT id FROM deliveries WHERE channel = 'slack' "
                "AND available_at <= UTC_TIMESTAMP(3) ORDER BY available_at LIMIT 4 FOR UPDATE"
            )
        ).scalar_one()
    assert "ix_ready" in plan
    assert "Sort" not in plan


def test_all_deliveries_are_saved_in_one_statement(queue, engine):
    statements = []

    def count(conn, cursor, statement, parameters, context, executemany):
        statements.append(str(cursor._executed))

    event.listen(engine, "after_cursor_execute", count)
    try:
        queue.enqueue(make_notification(channels=("slack", "email", "sms")))
    finally:
        event.remove(engine, "after_cursor_execute", count)
    inserts = [item for item in statements if "INTO deliveries" in item]
    assert len(inserts) == 1
    assert all(name in inserts[0] for name in ("1-slack", "1-email", "1-sms"))


def test_simultaneous_requests_on_an_old_key_create_one(queue, engine, rows):
    queue.enqueue(make_notification(99, key="k"))
    with engine.begin() as db:
        db.execute(text("UPDATE notifications SET created_at = created_at - INTERVAL 25 HOUR"))
    with ThreadPoolExecutor(8) as pool:
        accepted = list(pool.map(lambda n: queue.enqueue(make_notification(n, key="k")), range(8)))
    assert len({item.notification_id for item in accepted}) == 1
    assert len(rows()) == 2


def test_retry_after_a_lost_answer_does_not_duplicate(queue, rows, monkeypatch):
    """MySQL confirma, pero la respuesta se pierde: quien llama ve un error y repite."""
    insert = queue._insert

    def insert_and_lose_the_answer(notification):
        insert(notification)
        raise StorageUnavailable("conexión perdida")

    with monkeypatch.context() as patch:
        patch.setattr(queue, "_insert", insert_and_lose_the_answer)
        with pytest.raises(StorageUnavailable):
            queue.enqueue(make_notification(1, key="k"))
    assert queue.enqueue(make_notification(2, key="k")).notification_id == "notification-1"
    assert len(rows()) == 1


def test_deadlock_is_repeated(queue, engine, rows):
    """MySQL puede elegir como víctima a cualquiera de varias peticiones simultáneas."""
    pending = ["SIGNAL SQLSTATE '40001' SET MYSQL_ERRNO = 1213"]

    def fail_once(conn, cursor, statement, parameters, context, executemany):
        return (pending.pop(), ()) if pending else (statement, parameters)

    event.listen(engine, "before_cursor_execute", fail_once, retval=True)
    try:
        assert not queue.enqueue(make_notification(key="k")).replayed
    finally:
        event.remove(engine, "before_cursor_execute", fail_once)
    assert len(rows()) == 1


def test_no_free_connections_is_reported_as_unavailable(database_url):
    engine = create_engine(database_url, pool_size=1, max_overflow=0, pool_timeout=0.05)
    with engine.connect(), pytest.raises(StorageUnavailable):
        MySQLQueue(engine).enqueue(make_notification())
    engine.dispose()


def conflict_times(queue, times):
    """Simula que otra petición gana la clave y la libera antes de poder leerla."""
    insert, left = queue._insert, [IntegrityError("INSERT", {}, Exception("1062"))] * times

    def fail_then_insert(notification):
        if left:
            raise left.pop()
        return insert(notification)

    return fail_then_insert


def test_key_released_between_the_conflict_and_the_lookup(queue, monkeypatch):
    monkeypatch.setattr(queue, "_insert", conflict_times(queue, 1))
    assert not queue.enqueue(make_notification(key="k")).replayed


def test_endless_conflict_asks_the_caller_to_retry(queue, monkeypatch, rows):
    monkeypatch.setattr(queue, "_insert", conflict_times(queue, 99))
    with pytest.raises(StorageUnavailable):
        queue.enqueue(make_notification(key="k"))
    assert rows() == []


def test_conflict_without_a_key_is_not_hidden(queue):
    queue.enqueue(make_notification())
    with pytest.raises(IntegrityError):
        queue.enqueue(make_notification())
