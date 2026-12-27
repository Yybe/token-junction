"""Every service in one process, for free hosts that give us a single small container (512 MB, 0.1 CPU).

Same code as the docker-compose setup, only packed differently: this file does what Caddy does (send each path to
its service) and runs the two workers as background tasks. One process instead of five saves about 200 MB.
"""
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import agent, control, eval_worker, gateway, trace_worker
from .config import MAX_BODY_BYTES


@asynccontextmanager
async def lifespan(_):
    # Control first: it creates the tables the others need.
    async with (control.lifespan(control.app), gateway.lifespan(gateway.app), agent.lifespan(agent.app)):
        workers = [asyncio.create_task(worker.main()) for worker in (trace_worker, eval_worker)]
        yield
        for worker in workers:
            worker.cancel()


services = FastAPI(lifespan=lifespan)


def limited(receive):
    """A body that is too large ends as if the caller had hung up, before it fills our memory. The gateway checks its
    own requests, because it answers with a proper error."""
    size = 0

    async def receive_some():
        nonlocal size
        message = await receive()
        size += len(message.get("body", b""))
        return message if size <= MAX_BODY_BYTES else {"type": "http.disconnect"}
    return receive_some


async def app(scope, receive, send):
    path = scope.get("path", "")
    if scope["type"] == "lifespan":
        service = services
    elif path.startswith("/v1/"):
        service = gateway.app
    elif path == "/agent" or path.startswith("/agent/"):
        service, receive = agent.app, limited(receive)
    else:
        service, receive = control.app, limited(receive)
    await service(scope, receive, send)
