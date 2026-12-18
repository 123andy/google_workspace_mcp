"""The Valkey per-minute counter script on a real server (opt-in).

Set ``TEST_VALKEY_HOST`` (and ``TEST_VALKEY_PORT``, default 6379) to run, e.g.
against ``docker run -d --rm -p 56379:6379 valkey/valkey:8``.
"""

import asyncio
import os
import uuid

import pytest

pytest.importorskip("glide", reason="valkey extra not installed")

from core.valkey_storage import (  # noqa: E402
    ResilientValkeyStore,
    build_valkey_client_config,
)

HOST = os.environ.get("TEST_VALKEY_HOST", "")
PORT = os.environ.get("TEST_VALKEY_PORT", "6379")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not HOST, reason="TEST_VALKEY_HOST not set"),
]


@pytest.mark.asyncio
async def test_script_counts_concurrent_adds_and_sets_the_expiry() -> None:
    store = ResilientValkeyStore(
        config=build_valkey_client_config(
            {
                "WORKSPACE_MCP_OAUTH_PROXY_VALKEY_HOST": HOST,
                "WORKSPACE_MCP_OAUTH_PROXY_VALKEY_PORT": PORT,
            }
        )
    )
    key = f"test:gmail_units:{uuid.uuid4()}"
    try:
        totals = await asyncio.gather(
            *(store.increment_with_expiry(key, 60, 120) for _ in range(20))
        )
        assert sorted(totals) == list(range(60, 60 * 20 + 1, 60))
        ttl = await store._connected_client.ttl(key)
        assert 0 < ttl <= 120
    finally:
        await store._connected_client.delete([key])
        await store.close()
