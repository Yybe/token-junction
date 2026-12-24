"""Requests per minute and monthly budgets. Both are Lua scripts, because "check then add"
must be one atomic step: two requests arriving together must not both see the last free slot."""
import time
from datetime import datetime, timezone

from .db import redis

# Sliding window: one sorted-set entry per request in the last 60 s.
# A fixed window per clock minute would allow twice the limit around the minute boundary.
RPM = redis and redis.register_script("""
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1] - 60000)
local used = redis.call('ZCARD', KEYS[1])
if used >= tonumber(ARGV[2]) then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  return {0, oldest[2] or ARGV[1]}
end
redis.call('ZADD', KEYS[1], ARGV[1], ARGV[3])
redis.call('PEXPIRE', KEYS[1], 60000)
return {1, ARGV[2] - used - 1}
""")

# spent + reserved is compared with the budget. "reserved" is the estimated cost of requests still
# running, so 100 parallel requests cannot all slip in under a nearly used-up budget.
RESERVE = redis and redis.register_script("""
if redis.call('EXISTS', KEYS[1]) == 0 then return 'unknown' end
local limits = {inr = ARGV[1], tokens = ARGV[2]}
for field, limit in pairs(limits) do
  if limit ~= '' then
    local used = tonumber(redis.call('HGET', KEYS[1], field) or 0) + tonumber(redis.call('HGET', KEYS[2], field) or 0)
    if used >= tonumber(limit) then return field end
  end
end
redis.call('HINCRBYFLOAT', KEYS[2], 'inr', ARGV[3])
redis.call('HINCRBYFLOAT', KEYS[2], 'tokens', ARGV[4])
redis.call('EXPIRE', KEYS[2], 300)
return 'ok'
""")


async def take_request_slot(key_id, rpm, request_id):
    """Returns (allowed, remaining, retry_after_seconds)."""
    now = int(time.time() * 1000)
    allowed, value = await RPM(keys=[f"rpm:{key_id}"], args=[now, rpm, request_id])
    if allowed:
        return True, int(value), 0
    return False, 0, max(1, -(-(int(float(value)) + 60000 - now) // 1000))  # rounded up


async def take_model_quota(model):
    """Counts one real provider call. False if the model used up our cap for this minute or day (UTC)."""
    now = datetime.now(timezone.utc)
    # Minute first: a call refused here must not eat into the day.
    for cap, period, ttl in ((model.per_minute, f"{now:%Y-%m-%dT%H:%M}", 120), (model.per_day, f"{now:%Y-%m-%d}", 172800)):
        async with redis.pipeline() as pipe:
            pipe.incr(f"quota:{model.name}:{period}")
            pipe.expire(f"quota:{model.name}:{period}", ttl)
            used, _ = await pipe.execute()
        if used > cap:
            return False
    return True


def month_start():
    return datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def budget_keys(team_id):
    return [f"spent:{team_id}:{month_start():%Y-%m}", f"reserved:{team_id}"]


async def reserve(db, team, est_inr, est_tokens):
    """Returns None if the request may run, else which budget is used up: 'inr' or 'tokens'."""
    keys = budget_keys(team["id"])
    args = ["" if v is None else v for v in (team["budget_inr"], team["budget_tokens"])] + [est_inr, est_tokens]
    result = await RESERVE(keys=keys, args=args)
    if result == "unknown":
        # First request this month, or Redis lost its data: rebuild the counter from the traces.
        row = await db.fetchrow("SELECT coalesce(sum(cost_inr), 0) AS inr, coalesce(sum(prompt_tokens + "
                                "completion_tokens), 0) AS tokens FROM traces WHERE team_id = $1 AND ts >= $2",
                                team["id"], month_start())
        async with redis.pipeline() as pipe:
            pipe.hsetnx(keys[0], "inr", float(row["inr"]))
            pipe.hsetnx(keys[0], "tokens", int(row["tokens"]))
            pipe.expire(keys[0], 40 * 86400)
            await pipe.execute()
        result = await RESERVE(keys=keys, args=args)
    return None if result == "ok" else result


async def settle(team_id, est_inr, est_tokens, inr, tokens):
    """Replaces the estimate with what the provider really counted."""
    spent, reserved = budget_keys(team_id)
    async with redis.pipeline() as pipe:
        pipe.hincrbyfloat(spent, "inr", inr)
        pipe.hincrbyfloat(spent, "tokens", tokens)
        pipe.hincrbyfloat(reserved, "inr", -est_inr)
        pipe.hincrbyfloat(reserved, "tokens", -est_tokens)
        await pipe.execute()


async def spent_this_month(team_id):
    values = await redis.hgetall(budget_keys(team_id)[0])
    return float(values.get("inr", 0)), int(float(values.get("tokens", 0)))


async def spent_this_month_many(team_ids):
    """spent_this_month for many teams in one round trip, as {team_id: (inr, tokens)}."""
    async with redis.pipeline() as pipe:
        for team_id in team_ids:
            pipe.hgetall(budget_keys(team_id)[0])
        rows = await pipe.execute()
    return {team_id: (float(v.get("inr", 0)), int(float(v.get("tokens", 0)))) for team_id, v in zip(team_ids, rows, strict=True)}
