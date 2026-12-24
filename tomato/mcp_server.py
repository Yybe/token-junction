"""MCP server at /mcp, so an AI assistant can ask "which team spent the most yesterday?".

Read-only, and it shows nothing the open dashboard does not show.
"""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from . import reports

INDIA = ZoneInfo("Asia/Kolkata")  # "yesterday" means yesterday for Tomato's teams


def build(get_db):
    server = FastMCP(
        "tomato-platform", stateless_http=True, json_response=True, streamable_http_path="/mcp",
        # The host check protects servers on a developer's own machine. Ours is public and read-only.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    @server.tool()
    async def spend_by_team(day: str = "yesterday") -> dict:
        """Spend in rupees, tokens and requests per team for one day in India time, highest spend first.
        day is "today", "yesterday" or a date like 2026-12-25."""
        today = datetime.now(INDIA).date()
        wanted = {"today": today, "yesterday": today - timedelta(days=1)}.get(day) or date.fromisoformat(day)
        start = datetime.combine(wanted, time(), INDIA)
        rows = await get_db().fetch(
            "SELECT t.name AS team, sum(x.cost_inr) AS spend_inr, sum(x.prompt_tokens + x.completion_tokens) AS tokens, "
            "count(*) AS requests FROM traces x JOIN teams t ON t.id = x.team_id WHERE x.ts >= $1 AND x.ts < $2 "
            "GROUP BY t.name ORDER BY spend_inr DESC LIMIT 20", start, start + timedelta(days=1))
        return {"day": wanted.isoformat(), "teams": [dict(r) for r in rows]}

    @server.tool()
    async def gateway_health(hours: int = 24) -> dict:
        """Latency p50 and p95, error rate, cache hit rate, fallback rate and spend over the last hours."""
        return await reports.stats(get_db(), min(max(hours, 1), 720))

    @server.tool()
    async def recent_problems(limit: int = 10) -> list[dict]:
        """The latest requests that failed or needed a fallback, with every provider attempt."""
        rows = await get_db().fetch(
            "SELECT x.id::text, x.ts::text, t.name AS team, x.route, x.model, x.status, x.error, x.fallback, x.attempts "
            "FROM traces x JOIN teams t ON t.id = x.team_id WHERE x.status >= 500 OR x.fallback "
            "ORDER BY x.ts DESC LIMIT $1", min(max(limit, 1), 50))
        return [dict(r) for r in rows]

    @server.tool()
    async def shadow_comparison(hours: int = 24) -> list[dict]:
        """Shadow traffic: for each team, the live model against the candidate model on the same requests.
        Latency, cost, and how often the two gave the same answer."""
        return await reports.shadow_report(get_db(), min(max(hours, 1), 720))

    return server
