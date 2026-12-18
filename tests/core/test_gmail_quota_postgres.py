"""The Gmail per-minute unit counter on a real Postgres (opt-in).

Set ``TEST_POSTGRES_DSN`` to run; see ``test_upload_relay_lease_postgres.py``.
Each "replica" is its own store with its own pool, as in production.
"""

import asyncio
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import pytest_asyncio

pytest.importorskip("asyncpg", reason="postgres extra not installed")

import core.gmail_quota as gq  # noqa: E402
from core.storage_postgres import SweepingPostgreSQLStore  # noqa: E402

TEST_DSN = os.environ.get("TEST_POSTGRES_DSN", "")
_KV_TABLE = "test_gmail_quota_kv"
_COUNTER_TABLE = "test_gmail_quota_units"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DSN, reason="TEST_POSTGRES_DSN not set"),
]


@pytest_asyncio.fixture
async def replicas():
    stores = [
        SweepingPostgreSQLStore(
            url=TEST_DSN, table_name=_KV_TABLE, pool_min_size=1, pool_max_size=4
        )
        for _ in range(2)
    ]
    for store in stores:
        await store.setup()
        await store.ensure_minute_counter_table(_COUNTER_TABLE)
    try:
        yield stores
    finally:
        await stores[0]._pool.execute(f"DROP TABLE IF EXISTS {_COUNTER_TABLE}")
        await stores[0]._pool.execute(f"DROP TABLE IF EXISTS {_KV_TABLE}")
        for store in stores:
            await store.close()


@pytest.mark.asyncio
async def test_concurrent_adds_on_two_replicas_never_lose_units(replicas) -> None:
    results = await asyncio.gather(
        *(
            replicas[i % 2].add_minute_units(_COUNTER_TABLE, "a@example.com", 60)
            for i in range(40)
        )
    )
    assert sorted(results) == list(range(60, 60 * 40 + 1, 60))
    assert await replicas[0].add_minute_units(_COUNTER_TABLE, "b@example.com", 5) == 5


@pytest.mark.asyncio
async def test_ensure_table_is_idempotent_and_old_minutes_are_swept(replicas) -> None:
    store = replicas[0]
    await store.ensure_minute_counter_table(_COUNTER_TABLE)
    await store.add_minute_units(_COUNTER_TABLE, "a@example.com", 5)
    await store._pool.execute(
        f"INSERT INTO {_COUNTER_TABLE} VALUES ('old@example.com', "
        "now() - interval '2 hours', 99)"
    )

    await store._sweep_counter(_COUNTER_TABLE)

    subjects = await store._pool.fetch(f"SELECT subject FROM {_COUNTER_TABLE}")
    assert [row["subject"] for row in subjects] == ["a@example.com"]


@pytest.mark.asyncio
async def test_invalid_table_names_are_rejected(replicas) -> None:
    with pytest.raises(ValueError):
        await replicas[0].add_minute_units("units; drop table x", "a", 1)


def test_worker_threads_count_through_the_server_loop() -> None:
    """The production path: worker threads reach the pool on the loop that owns it."""
    loop = asyncio.new_event_loop()
    runner = threading.Thread(target=loop.run_forever, daemon=True)
    runner.start()
    store = SweepingPostgreSQLStore(
        url=TEST_DSN, table_name=_KV_TABLE, pool_min_size=1, pool_max_size=4
    )
    backend = gq._PostgresCounter(store)

    def on_loop(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=10)

    try:
        on_loop(backend.prepare())
        counter = gq.GmailUnitCounter(backend, loop)
        with ThreadPoolExecutor(8) as pool:
            totals = list(
                pool.map(lambda _: counter.add("w@example.com", 20), range(16))
            )
        assert sorted(totals) == list(range(20, 20 * 16 + 1, 20))
    finally:
        on_loop(store._pool.execute(f"DROP TABLE IF EXISTS {gq.COUNTER_TABLE}"))
        on_loop(store._pool.execute(f"DROP TABLE IF EXISTS {_KV_TABLE}"))
        on_loop(store.close())
        loop.call_soon_threadsafe(loop.stop)
        runner.join()
        loop.close()


@pytest.mark.asyncio
async def test_add_creates_the_table_when_startup_could_not(replicas) -> None:
    store = replicas[0]
    await store._pool.execute(f"DROP TABLE IF EXISTS {_COUNTER_TABLE}")

    assert await store.add_minute_units(_COUNTER_TABLE, "a@example.com", 7) == 7
    assert await store.add_minute_units(_COUNTER_TABLE, "a@example.com", 3) == 10


@pytest.mark.asyncio
async def test_replicas_racing_to_create_the_table_all_count(replicas) -> None:
    """Fresh database, several replicas' first adds at once: none may fail."""
    await replicas[0]._pool.execute(f"DROP TABLE IF EXISTS {_COUNTER_TABLE}")
    extra = [
        SweepingPostgreSQLStore(
            url=TEST_DSN, table_name=_KV_TABLE, pool_min_size=1, pool_max_size=2
        )
        for _ in range(6)
    ]
    for store in extra:
        await store.setup()
    try:
        stores = replicas + extra
        for _ in range(5):
            await stores[0]._pool.execute(f"DROP TABLE IF EXISTS {_COUNTER_TABLE}")
            results = await asyncio.gather(
                *(
                    store.ensure_minute_counter_table(_COUNTER_TABLE)
                    for store in stores
                ),
                *(
                    store.add_minute_units(_COUNTER_TABLE, "r@example.com", 1)
                    for store in stores
                ),
            )
            assert sorted(r for r in results if r is not None) == list(
                range(1, len(stores) + 1)
            )
    finally:
        for store in extra:
            await store.close()
