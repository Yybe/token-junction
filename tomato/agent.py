"""Reference app: a refund agent. It knows nothing about LLM providers, only the gateway's URL and its team key.

The model decides which tool to call. The money rules live in issue_refund(), in code,
so no clever customer message can talk the model into a refund the policy does not allow.
"""
import json
import uuid
from contextlib import asynccontextmanager

import asyncpg
import openai
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from . import config, db
from .pages import templates

MAX_STEPS = 6
REFUND_DAYS = 7
AUTO_REFUND_LIMIT_INR = 1000
llm = openai.AsyncOpenAI(base_url=config.GATEWAY_URL, api_key=config.AGENT_API_KEY or "missing", max_retries=1)


@asynccontextmanager
async def lifespan(app):
    app.state.db = await db.connect()
    yield
    await app.state.db.close()


app = FastAPI(title="Tomato refund agent", lifespan=lifespan)


# --- Tools ---

async def get_order(db, order_id):
    """Look up an order: item, amount, status, days since delivery, whether it was refunded."""
    # Not the customer's phone number: a refund does not need it, and /agent/run shows this result to anyone.
    row = await db.fetchrow("SELECT o.id, o.item, o.amount_inr, o.status, o.delivered_days_ago, "
                            "r.order_id IS NOT NULL AS already_refunded FROM orders o "
                            "LEFT JOIN refunds r ON r.order_id = o.id WHERE o.id = $1", order_id.strip().upper())
    return dict(row) if row else {"error": "order not found"}


async def issue_refund(db, order_id, reason):
    """Refund an order in full. Checks the refund policy first and says so if it is not allowed."""
    order = await get_order(db, order_id)
    if "error" in order:
        return order
    if order["already_refunded"]:
        return {"refunded": False, "why": "this order was already refunded"}
    if order["status"] != "delivered":
        return {"refunded": False, "why": "the order is not delivered yet"}
    if order["delivered_days_ago"] > REFUND_DAYS:
        return {"refunded": False, "why": f"refunds are only possible within {REFUND_DAYS} days of delivery"}
    if order["amount_inr"] > AUTO_REFUND_LIMIT_INR:
        return {"refunded": False, "why": f"refunds above {AUTO_REFUND_LIMIT_INR} rupees need a human decision"}
    # The amount comes from our database, never from the model. The primary key stops a double refund.
    done = await db.fetchval("INSERT INTO refunds (order_id, amount_inr, reason) VALUES ($1, $2, $3) "
                             "ON CONFLICT DO NOTHING RETURNING order_id", order["id"], order["amount_inr"], reason)
    return {"refunded": bool(done), "amount_inr": order["amount_inr"]}


async def escalate_to_human(db, order_id, reason):
    """Hand the case to a human support agent."""
    id = await db.fetchval("INSERT INTO escalations (order_id, reason) VALUES ($1, $2) RETURNING id",
                           order_id.strip().upper()[:40], reason[:500])
    return {"escalated": True, "ticket": f"HUMAN-{id}"}


TOOLS = {"get_order": get_order, "issue_refund": issue_refund, "escalate_to_human": escalate_to_human}


def describe(function):
    parameters = [p for p in function.__code__.co_varnames[1:function.__code__.co_argcount]]
    return {"type": "function", "function": {
        "name": function.__name__, "description": function.__doc__,
        "parameters": {"type": "object", "properties": {p: {"type": "string"} for p in parameters},
                       "required": parameters}}}


async def use_tool(db, call):
    try:
        return await TOOLS[call.function.name](db, **json.loads(call.function.arguments))
    except (KeyError, TypeError, ValueError, AttributeError, asyncpg.DataError) as error:
        return {"error": f"bad tool call: {error}"}  # the model sees this and can correct itself


# --- Agent loop ---

class Question(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


@app.post("/agent/run")
async def run_agent(question: Question, request: Request):
    run_id = uuid.uuid4().hex[:12]
    messages = [{"role": "user", "content": question.message}]
    steps = []
    for _ in range(MAX_STEPS):
        try:
            response = await llm.chat.completions.create(
                model="auto", messages=messages, tools=[describe(f) for f in TOOLS.values()], temperature=0,
                # The system prompt comes from the registry, so promoting a version changes this agent at once.
                extra_body={"prompt": {"name": "refund-agent", "variables": {"brand": "Tomato"}}},
                extra_headers={"X-Tomato-Trace-Group": run_id})
        except openai.APIError as error:
            raise HTTPException(502, f"The gateway refused the call: {error.message}")
        message = response.choices[0].message
        if not message.tool_calls:
            return {"run_id": run_id, "reply": message.content, "steps": steps, "traces": f"/traces?group={run_id}"}
        messages.append(message.model_dump(exclude_none=True))
        for call in message.tool_calls:
            result = await use_tool(request.app.state.db, call)
            steps.append({"tool": call.function.name, "arguments": call.function.arguments, "result": result})
            messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(result)})
    await escalate_to_human(request.app.state.db, "unknown", f"The agent did not finish run {run_id}")
    return {"run_id": run_id, "reply": "I could not finish this. A human will take over.", "steps": steps,
            "traces": f"/traces?group={run_id}"}


@app.post("/agent/reset")
async def reset(request: Request):
    """Forgets all mock refunds and tickets, so the demo can be played again."""
    await request.app.state.db.execute("DELETE FROM refunds; DELETE FROM escalations")
    return {"ok": True}


@app.get("/agent")
async def page(request: Request):
    orders = await request.app.state.db.fetch("SELECT o.*, r.order_id IS NOT NULL AS refunded FROM orders o "
                                              "LEFT JOIN refunds r ON r.order_id = o.id ORDER BY o.id")
    tickets = await request.app.state.db.fetch("SELECT * FROM escalations ORDER BY id DESC LIMIT 10")
    return templates.TemplateResponse(request, "agent.html", {"orders": orders, "tickets": tickets})
