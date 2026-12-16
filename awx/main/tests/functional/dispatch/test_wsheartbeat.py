"""ws heartbeat round-trip through the configured database's real broker.

Runs on PostgreSQL (pg_notify) and SQL Server (Service Broker): the beacon
is published the way run_ws_heartbeat publishes it, and received by the
same receive loop wsrelay runs.
"""

import asyncio
import json
from unittest import mock

import pytest
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import connection

from awx.main.wsrelay import HEARTBEAT_CHANNEL, WebSocketRelayManager, heartbeat_broker

requires_real_broker = pytest.mark.skipif(connection.vendor not in ("postgresql", "microsoft"), reason="needs a database with a notification broker")


def make_manager(local_hostname):
    manager = WebSocketRelayManager.__new__(WebSocketRelayManager)
    manager.local_hostname = local_hostname
    manager.known_hosts = {}
    manager.relay_connections = {}
    manager.stats_mgr = mock.MagicMock()
    return manager


async def publish_until(publisher, payload, done):
    """Repeat the beacon until it lands, as run_ws_heartbeat does, so the
    test does not depend on when the listener finished subscribing."""
    async with asyncio.timeout(15):
        while not done():
            await sync_to_async(publisher.publish_message)(message=json.dumps(payload))
            await asyncio.sleep(0.2)


@pytest.fixture
def publisher():
    broker = heartbeat_broker()
    yield broker
    broker.close()


@requires_real_broker
@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['online', 'offline'])
async def test_wsheartbeat_round_trip(publisher, action):
    manager = make_manager("local-web")
    if action == 'offline':
        manager.known_hosts["remote-web"] = "10.9.9.9"
        finished = asyncio.get_running_loop().create_future()
        finished.set_result(None)
        manager.relay_connections["remote-web"] = mock.MagicMock(async_task=finished)

    broker = heartbeat_broker(channels=[HEARTBEAT_CHANNEL])
    await manager.retire_stale_registrations(broker)
    task = asyncio.get_running_loop().create_task(manager.on_ws_heartbeat(broker))
    try:
        payload = {"action": action, "hostname": "remote-web", "ip": "10.9.9.9"}
        if action == 'online':
            await publish_until(publisher, payload, lambda: "remote-web" in manager.known_hosts)
            assert manager.known_hosts["remote-web"] == "10.9.9.9"
            # A beacon from our own host must not add us: same host shares redis.
            await sync_to_async(publisher.publish_message)(message=json.dumps({"action": "online", "hostname": "local-web"}))
            await asyncio.sleep(1)
            assert "local-web" not in manager.known_hosts
        else:
            await publish_until(publisher, payload, lambda: "remote-web" not in manager.known_hosts)
            assert "remote-web" not in manager.relay_connections
            manager.stats_mgr.delete_remote_host_stats.assert_called_once_with("remote-web")
        if hasattr(broker, "snapshot"):
            # SQL Server: the registration is labelled as this host's wsrelay.
            rows = await sync_to_async(publisher.snapshot)(HEARTBEAT_CHANNEL)
            assert [row["node_id"] for row in rows] == [f"{settings.CLUSTER_HOST_ID}-wsrelay"]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    if hasattr(broker, "snapshot"):
        # SQL Server: the cancelled loop retired its registration.
        assert not await sync_to_async(publisher.snapshot)(HEARTBEAT_CHANNEL)
