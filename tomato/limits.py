"""Requests per minute and monthly budgets. Both are Lua scripts, because "check then add"
must be one atomic step: two requests arriving together must not both see the last free slot."""
import time
from datetime import datetime, timedelta, timezone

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
return {1, 0}
""")

# A request runs if spent + reserved + its own estimated cost fits in the budget. "reserved" is the estimated cost of
# requests still running, so 100 parallel requests cannot all slip in under a nearly used-up budget.
# The very first request always runs (unless the budget is 0): its estimate alone must not lock a small team out.
RESERVE_LUA = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 'unknown' end
for i, field in ipairs({'inr', 'tokens'}) do
  local limit, estimate = tonumber(ARGV[i]), tonumber(ARGV[i + 2])  -- limit is nil when the team has none
  if limit then
    local used = tonumber(redis.call('HGET', KEYS[1], field) or 0) + tonumber(redis.call('HGET', KEYS[2], field) or 0)
    if used >= limit or (used > 0 and used + estimate > limit) then return field end
  end
end
redis.call('HINCRBYFLOAT', KEYS[2], 'inr', ARGV[3])
redis.call('HINCRBYFLOAT', KEYS[2], 'tokens', ARGV[4])
redis.call('EXPIRE', KEYS[2], 300)
return 'ok'
"""
RESERVE = redis and redis.register_script(RESERVE_LUA)


# Replaces the estimate with the real numbers. If Redis lost the spend, it stays lost here: the next request rebuilds
# it from the traces, and a counter that starts with this one request would stop that. The reservations expire after 5 minutes. If this one is gone already,
# taking it off again would leave a negative rest, and the team could overspend by that much.
SETTLE_LUA = """
for i, field in ipairs({'inr', 'tokens'}) do
  if redis.call('EXISTS', KEYS[1]) == 1 then redis.call('HINCRBYFLOAT', KEYS[1], field, ARGV[i]) end
  if redis.call('HEXISTS', KEYS[2], field) == 1 then
    redis.call('HINCRBYFLOAT', KEYS[2], field, -tonumber(ARGV[i + 2]))
  end
end
"""
SETTLE = redis and redis.register_script(SETTLE_LUA)
INDIA = timezone(timedelta(hours=5, minutes=30))


async def take_request_slot(key_id, rpm, request_id):
    """Returns (allowed, retry_after_seconds)."""
    now = int(time.time() * 1000)
    allowed, oldest = await RPM(keys=[f"rpm:{key_id}"], args=[now, rpm, request_id])
    return bool(allowed), max(1, -(-(int(float(oldest)) + 60000 - now) // 1000))  # rounded up


async def take_model_quota(model):
    """Counts one real provider call. False if the model used up our cap for this minute or day (UTC)."""
    now = datetime.now(timezone.utc)
    # Minute first: a call refused here must not eat into the day.
    for cap, period, ttl in ((model.per_minute, f"{now:%Y-%m-%dT%H:%M}", 120),
                             (model.per_day, f"{now:%Y-%m-%d}", 172800)):
        async with redis.pipeline() as pipe:
            pipe.incr(f"quota:{model.name}:{period}")
            pipe.expire(f"quota:{model.name}:{period}", ttl)
            used, _ = await pipe.execute()
        if used > cap:
            return False
    return True


def month_start():
    """Budgets start again at midnight in India, where the teams are."""
    return datetime.now(INDIA).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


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
    await SETTLE(keys=budget_keys(team_id), args=[inr, tokens, est_inr, est_tokens])
