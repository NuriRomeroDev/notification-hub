from concurrent.futures import ThreadPoolExecutor

import pytest

from notification_hub.domain.errors import StorageUnavailable
from tests.fakes import FakeQueue

URL = "/v1/notifications/dispatch"
# El ejemplo del enunciado, sin cambios.
EXAMPLE = {
    "event_type": "USER_WELCOME",
    "channels": ["slack", "email"],
    "payload": {
        "user_id": "12345",
        "email": "dev@example.com",
        "message": "Bienvenido a la plataforma",
    },
}


@pytest.fixture
def client(queue, make_client):
    return make_client(queue)


def assert_problem(response, status, code):
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert (body["status"], body["code"]) == (status, code)
    assert body["type"] and body["title"] and body["detail"]
    return body


def test_accepts_the_example_from_the_challenge(client, rows):
    response = client.post(URL, json=EXAMPLE)
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "accepted"
    assert [(item["channel"], item["status"]) for item in body["deliveries"]] == [
        ("slack", "queued"),
        ("email", "queued"),
    ]
    saved = rows()
    assert {row.id for row in saved} == {item["delivery_id"] for item in body["deliveries"]}
    assert {row.notification_id for row in saved} == {body["notification_id"]}


def test_repeating_with_the_same_key_does_not_send_twice(client, rows):
    headers = {"Idempotency-Key": "welcome-12345"}
    first = client.post(URL, json=EXAMPLE, headers=headers)
    second = client.post(URL, json=EXAMPLE, headers=headers)
    assert second.status_code == 202
    assert second.json() == first.json()
    assert "Idempotency-Replayed" not in first.headers
    assert second.headers["Idempotency-Replayed"] == "true"
    assert len(rows()) == 2


def test_same_key_with_other_content(client):
    headers = {"Idempotency-Key": "welcome-12345"}
    client.post(URL, json=EXAMPLE, headers=headers)
    other = EXAMPLE | {"channels": ["email"]}
    assert_problem(client.post(URL, json=other, headers=headers), 422, "IDEMPOTENCY_KEY_REUSED")


def test_simultaneous_requests_with_the_same_key(client, rows):
    headers = {"Idempotency-Key": "welcome-12345"}
    with ThreadPoolExecutor(20) as pool:
        responses = list(
            pool.map(lambda _: client.post(URL, json=EXAMPLE, headers=headers), range(40))
        )
    assert {response.status_code for response in responses} == {202}
    assert len({response.text for response in responses}) == 1
    assert sum("Idempotency-Replayed" not in response.headers for response in responses) == 1
    assert len(rows()) == 2


def test_channel_order_does_not_change_the_request(client, rows):
    headers = {"Idempotency-Key": "welcome-12345"}
    for channels in (["slack", "email"], ["email", "slack"]):
        response = client.post(URL, json=EXAMPLE | {"channels": channels}, headers=headers)
        assert response.status_code == 202
    assert len(rows()) == 2


def test_same_key_from_another_service_is_independent(queue, make_client, rows):
    headers = {"Idempotency-Key": "welcome-12345"}
    for key in ("clave-billing", "clave-users"):
        response = make_client(queue, key=key).post(URL, json=EXAMPLE, headers=headers)
        assert "Idempotency-Replayed" not in response.headers
    assert len(rows()) == 4


@pytest.mark.parametrize("key", ["", "x" * 256, "con espacio"])
def test_invalid_idempotency_key(client, key):
    response = client.post(URL, json=EXAMPLE, headers={"Idempotency-Key": key})
    assert_problem(response, 400, "INVALID_REQUEST")


@pytest.mark.parametrize(
    "body",
    [
        b"{",
        b"[]",
        b'{"event_type": "USER_WELCOME"}',
        b'{"event_type": "user welcome", "payload": {}}',
        b'{"event_type": "USER_WELCOME", "payload": {}, "channels": []}',
        b'{"event_type": "USER_WELCOME", "payload": {}, "chanels": ["email"]}',
        b'{"event_type": "USER_WELCOME", "payload": "texto"}',
    ],
)
def test_malformed_requests(client, body):
    response = client.post(URL, content=body, headers={"Content-Type": "application/json"})
    assert assert_problem(response, 400, "INVALID_REQUEST")["errors"]


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"event_type": "NOPE"}, "UNKNOWN_EVENT_TYPE"),
        ({"channels": ["email", "pigeon"]}, "CHANNEL_NOT_AVAILABLE"),
        ({"payload": {}}, "INVALID_PAYLOAD"),
    ],
)
def test_requests_that_cannot_be_fulfilled(client, rows, changes, code):
    assert_problem(client.post(URL, json=EXAMPLE | changes), 422, code)
    assert rows() == []


def test_invalid_payload_names_the_field_and_the_channel(client):
    payload = {"user_id": "1", "message": "Hola"}
    body = assert_problem(
        client.post(URL, json=EXAMPLE | {"payload": payload}), 422, "INVALID_PAYLOAD"
    )
    [error] = body["errors"]
    assert (error["path"], error["channel"]) == ("payload.email", "email")


def test_text_that_is_not_valid_unicode(client):
    payload = b'{"user_id": "1", "email": "a@example.com", "message": "\\ud800"}'
    body = b'{"event_type": "USER_WELCOME", "payload": ' + payload + b"}"
    response = client.post(URL, content=body, headers={"Content-Type": "application/json"})
    assert response.status_code in (400, 422)


@pytest.mark.parametrize("header", [None, "Bearer otra", "Basic YTpi", "Bearer ñ".encode()])
def test_requires_a_valid_key(client, header):
    client.headers.pop("Authorization")
    headers = {"Authorization": header} if header else {}
    # El cuerpo inválido demuestra que la clave se revisa antes.
    response = client.post(URL, content=b"{", headers=headers)
    assert_problem(response, 401, "UNAUTHORIZED")
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_large_body_is_rejected_even_without_content_length(client):
    def chunks():
        for _ in range(70):
            yield b" " * 1024

    response = client.post(URL, content=chunks(), headers={"Content-Type": "application/json"})
    assert_problem(response, 413, "PAYLOAD_TOO_LARGE")


def test_only_json_is_accepted(client):
    response = client.post(URL, content=b"a=1", headers={"Content-Type": "text/plain"})
    assert_problem(response, 415, "UNSUPPORTED_MEDIA_TYPE")


def test_other_routes_and_methods(client):
    assert_problem(client.get("/nada"), 404, "NOT_FOUND")
    response = client.get(URL)
    assert_problem(response, 405, "METHOD_NOT_ALLOWED")
    assert response.headers["Allow"] == "POST"


class BrokenQueue(FakeQueue):
    def __init__(self, error):
        super().__init__()
        self.error = error

    def enqueue(self, notification):
        raise self.error


def test_storage_down(make_client):
    response = make_client(BrokenQueue(StorageUnavailable("caída"))).post(URL, json=EXAMPLE)
    assert_problem(response, 503, "STORAGE_UNAVAILABLE")
    assert response.headers["Retry-After"] == "5"


def test_unexpected_errors_reveal_nothing(make_client):
    response = make_client(BrokenQueue(RuntimeError("contraseña=123"))).post(URL, json=EXAMPLE)
    assert_problem(response, 500, "INTERNAL_ERROR")
    assert "123" not in response.text


def test_contract_is_published(client):
    operation = client.get("/openapi.json").json()["paths"][URL]["post"]
    schema = operation["requestBody"]["content"]["application/json"]["schema"]
    assert set(schema["required"]) == {"event_type", "payload"}
    assert operation["security"]
