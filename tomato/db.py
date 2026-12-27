"""Connections shared by every service."""
import json

import asyncpg
import redis.asyncio as redis_lib

from . import config

redis = redis_lib.from_url(config.REDIS_URL, decode_responses=True) if config.REDIS_URL else None


async def connect():
    async def setup(connection):
        # Read and write jsonb columns as plain Python objects.
        await connection.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")

    # Hosted Postgres adds options to the URL that asyncpg does not know. The only one we need is "use SSL".
    url, _, options = config.DATABASE_URL.partition("?")
    return await asyncpg.create_pool(url, min_size=1, max_size=config.DB_POOL_MAX, init=setup,
                                     ssl="require" if "ssl" in options else None, max_inactive_connection_lifetime=60)
