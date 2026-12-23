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
    elif startup_error:
        await health_app(scope, receive, send)
    else:
        await service_for(scope["path"])(scope, receive, send)


startup_error = None


def health_app(scope, receive, send):
    """Answers /healthz when startup failed, so the host's health check and we can see why."""
    async def respond():
        body = f'{{"ok": false, "startup_error": "{startup_error}"}}'.encode()
        # /healthz answers 200 so the host still deploys this version and we can read the reason.
        status = 200 if scope["path"] == "/healthz" else 503
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})
    return respond()


async def run_everything(receive, send):
    global startup_error
    await receive()  # "startup"
    async with AsyncExitStack() as stack:
        # Control first: it creates the tables the others need.
        try:
            for service in (control.app, gateway.app, agent.app):
                await stack.enter_async_context(service.router.lifespan_context(service))
        except Exception as error:
            # Only the error type and a short text. Never the database URL, which holds a password.
            startup_error = type(error).__name__ + ": " + str(error).split("://")[0][:150].replace('"', "'")
            print("startup failed:", startup_error, flush=True)
            # Keep running, answering 503 with the reason, instead of a silent crash loop.
            await send({"type": "lifespan.startup.complete"})
            await receive()  # "shutdown"
            await send({"type": "lifespan.shutdown.complete"})
            return
        workers = [asyncio.create_task(worker.main()) for worker in (trace_worker, eval_worker)]
        await send({"type": "lifespan.startup.complete"})
        await receive()  # "shutdown"
        for worker in workers:
            worker.cancel()
    await send({"type": "lifespan.shutdown.complete"})
