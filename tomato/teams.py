"""Teams and API keys: written by the control plane, read by the gateway."""
import hashlib
import logging
import secrets
import time

import asyncpg

CACHE_S = 5  # an admin change reaches the hot path within this many seconds
OUTAGE_S = 900  # if Postgres is down, a team we know keeps working this long
_cache = {}


def hash_key(key):
    # Keys are long and random, so a plain fast hash is enough (unlike for passwords).
    return hashlib.sha256(key.encode()).hexdigest()


async def find_by_key(db, key):
    """The team behind an API key as a dict, or None. Cached briefly to keep Postgres off the hot path."""
    key_hash = hash_key(key)
    team, expires = _cache.get(key_hash, (None, 0))
    if time.monotonic() < expires:
        return team
    try:
        row = await load(db, key_hash)
    except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
        if team is None or time.monotonic() > expires + OUTAGE_S:
            raise
        logging.warning("Postgres is not reachable, using the settings we remember for team %s", team["id"])
        return team
    if row is None:
        _cache.pop(key_hash, None)
        return None
    _cache[key_hash] = (dict(row), time.monotonic() + CACHE_S)
    return dict(row)


async def load(db, key_hash):
    return await db.fetchrow(
        "SELECT t.*, k.id AS key_id, k.rpm, "
        "  (SELECT coalesce(jsonb_object_agg(r.name, r.policy), '{}') FROM routes r WHERE r.team_id = t.id) AS routes "
        "FROM api_keys k JOIN teams t ON t.id = k.team_id WHERE k.key_hash = $1 AND NOT k.revoked", key_hash)


async def create_key(db, team_id, rpm=600, key=None):
    """Returns the full key. This is the only moment it is visible."""
    key = key or "tk-" + secrets.token_urlsafe(24)
    await db.execute("INSERT INTO api_keys (team_id, key_hash, prefix, rpm) VALUES ($1, $2, $3, $4) "
                     "ON CONFLICT (key_hash) DO NOTHING", team_id, hash_key(key), key[:8], rpm)
    return key
