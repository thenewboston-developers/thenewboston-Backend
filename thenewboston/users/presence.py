"""Track authenticated notification sockets across workers, including multiple tabs per user."""

import logging
from functools import cache
from time import time

from django.conf import settings
from redis import Redis, RedisError

logger = logging.getLogger(__name__)

CONNECTIONS_KEY = 'users:online_connections'
# Allow for missed 45-second heartbeats and browser throttling of background tabs.
TIMEOUT_SECONDS = 150


@cache
def _client():
    # Presence is best-effort. Bound the wait on the shared consumer thread independently of order processing.
    return Redis.from_url(
        settings.ORDER_PROCESSING_REDIS_URL, decode_responses=True, socket_connect_timeout=0.25, socket_timeout=0.25
    )


def heartbeat(connection):
    now = time()
    try:
        with _client().pipeline() as pipeline:
            pipeline.zremrangebyscore(CONNECTIONS_KEY, '-inf', now)
            pipeline.zadd(CONNECTIONS_KEY, {connection: now + TIMEOUT_SECONDS})
            pipeline.expire(CONNECTIONS_KEY, TIMEOUT_SECONDS)
            pipeline.execute()
    except RedisError:
        logger.warning('Unable to refresh user presence', exc_info=True)


def disconnect(connection):
    try:
        _client().zrem(CONNECTIONS_KEY, connection)
    except RedisError:
        logger.warning('Unable to clear user presence', exc_info=True)


def online_user_ids():
    try:
        connections = _client().zrangebyscore(CONNECTIONS_KEY, f'({time()}', '+inf')
    except RedisError:
        logger.warning('Unable to read user presence', exc_info=True)
        return set()
    return {int(connection.partition(':')[0]) for connection in connections}
