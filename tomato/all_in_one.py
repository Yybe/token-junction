"""Every service in one process, for free hosts that give us a single small container (512 MB, 0.1 CPU).

Same code as the docker-compose setup, only packed differently: this file does what Caddy does (send each path to
its service) and runs the two workers as background tasks. One process instead of five saves about 200 MB.
"""
import asyncio
from contextlib import AsyncExitStack

from . import agent, control, eval_worker, gateway, trace_worker


def service_for(path):
    if path.startswith("/v1/"):
        return gateway.app
    if path == "/agent" or path.startswith("/agent/"):
        return agent.app
    return control.app


async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        await run_everything(receive, send)
    else:
        await service_for(scope["path"])(scope, receive, send)


async def run_everything(receive, send):
    await receive()  # "startup"
    async with AsyncExitStack() as stack:
        # Control first: it creates the tables the others need.
        for service in (control.app, gateway.app, agent.app):
            await stack.enter_async_context(service.router.lifespan_context(service))
        workers = [asyncio.create_task(worker.main()) for worker in (trace_worker, eval_worker)]
        await send({"type": "lifespan.startup.complete"})
        await receive()  # "shutdown"
        for worker in workers:
            worker.cancel()
    await send({"type": "lifespan.shutdown.complete"})
