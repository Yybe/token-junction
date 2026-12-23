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

    return await asyncpg.create_pool(config.DATABASE_URL, min_size=2, max_size=10, init=setup)
