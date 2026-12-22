"""Mide la latencia del endpoint a ritmo constante.

python dev/load_test.py [--rate 100] [--seconds 30] [--url ...] [--key ...]
"""

import argparse
import asyncio
import statistics
import time
from collections import Counter

import httpx

BODY = {
    "event_type": "USER_WELCOME",
    "channels": ["sms", "email"],
    "payload": {
        "user_id": "12345",
        "email": "dev@example.com",
        "phone": "+525512345678",
        "message": "Bienvenido a la plataforma",
    },
}


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8000/v1/notifications/dispatch")
    parser.add_argument("--key", default="clave-de-desarrollo")
    parser.add_argument("--rate", type=int, default=100)
    parser.add_argument("--seconds", type=int, default=30)
    args = parser.parse_args()

    latencies: list[float] = []
    results: Counter[str] = Counter()

    async def send(client: httpx.AsyncClient, planned: float) -> None:
        try:
            response = await client.post(args.url, json=BODY)
            results[str(response.status_code)] += 1
        except httpx.TransportError as error:
            results[type(error).__name__] += 1
        # Desde la hora prevista: si el servidor se atasca, la espera también cuenta.
        latencies.append((time.perf_counter() - planned) * 1000)

    async with (
        httpx.AsyncClient(headers={"Authorization": f"Bearer {args.key}"}, timeout=10) as client,
        asyncio.TaskGroup() as group,
    ):
        start = time.perf_counter()
        for number in range(args.rate * args.seconds):
            planned = start + number / args.rate
            await asyncio.sleep(max(0, planned - time.perf_counter()))
            group.create_task(send(client, planned))

    cuts = statistics.quantiles(latencies, n=100)
    print(f"Peticiones: {len(latencies)} a {args.rate}/s   Respuestas: {dict(results)}")
    print(f"p50 {cuts[49]:.1f} ms   p95 {cuts[94]:.1f} ms   p99 {cuts[98]:.1f} ms")


asyncio.run(main())
